"""Resource gates and interruption behavior of the fixed no-DA bridge runner."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from streamflow_getter.nwm.retrospective_bulk import continuation_bridge as b
from streamflow_getter.nwm.retrospective_bulk.continuation_plan import (
    iter_no_da_sources,
)
from streamflow_getter.nwm.retrospective_bulk.continuation_sources import (
    NoDASourceSnapshot,
)


@pytest.fixture
def bridge_environment(monkeypatch, tmp_path):
    reference = tmp_path / "retrospective.zarr"
    reference.mkdir()
    (reference / "sentinel").write_bytes(b"original archive")
    destination = tmp_path / "continuation"
    ids = np.array([101, 179, 181], dtype="<i8")
    calls = []
    snapshots = tuple(
        NoDASourceSnapshot(source, "123456", 100, "etag")
        for source in iter_no_da_sources(b._bridge_segment())
    )

    def reference_ids(path):
        calls.append(("reference", path))
        return ids.copy()

    def inventory(segment, **kwargs):
        calls.append(("metadata", segment.logical_hours))
        return snapshots

    monkeypatch.setattr(b, "read_reference_feature_ids", reference_ids)
    monkeypatch.setattr(b, "inspect_no_da_sources", inventory)
    monkeypatch.setattr(b, "_available_bytes", lambda path: 100_000)
    monkeypatch.setattr(
        b,
        "required_segment_disk_bytes",
        lambda segment, *, min_free_bytes: 1000 + min_free_bytes,
    )
    limits = b.NoDABridgeLimits(max_source_bytes=3000, min_free_bytes=100)
    return reference, destination, ids, snapshots, calls, limits


def test_preflight_only_reads_coordinates_and_metadata(bridge_environment):
    reference, destination, ids, _, calls, limits = bridge_environment
    prepared = b.prepare_no_da_bridge(reference, destination, limits=limits)
    assert [entry[0] for entry in calls] == ["reference", "metadata"]
    assert prepared.total_source_bytes == 2400
    assert prepared.required_free_bytes == 3500
    assert not destination.exists()
    assert not prepared.reference_feature_ids.flags.writeable
    np.testing.assert_array_equal(prepared.reference_feature_ids, ids)
    assert (reference / "sentinel").read_bytes() == b"original archive"


@pytest.mark.parametrize(
    "limits",
    [
        b.NoDABridgeLimits(max_source_bytes=0),
        b.NoDABridgeLimits(max_source_bytes=2 * 1024**3 + 1),
        b.NoDABridgeLimits(min_free_bytes=-1),
        b.NoDABridgeLimits(timeout_seconds=float("nan")),
        b.NoDABridgeLimits(timeout_seconds=True),
    ],
)
def test_invalid_limits_fail_before_metadata_access(bridge_environment, limits):
    reference, destination, _, _, calls, _ = bridge_environment
    with pytest.raises(ValueError):
        b.prepare_no_da_bridge(reference, destination, limits=limits)
    assert calls == []
    assert not destination.exists()


def test_payload_budget_failure_creates_no_files(bridge_environment):
    reference, destination, _, _, calls, limits = bridge_environment
    with pytest.raises(ValueError, match="max_source_bytes"):
        b.prepare_no_da_bridge(
            reference, destination, limits=replace(limits, max_source_bytes=2000)
        )
    assert [entry[0] for entry in calls] == ["reference", "metadata"]
    assert not destination.exists()


def test_disk_budget_failure_creates_no_files(bridge_environment, monkeypatch):
    reference, destination, _, _, _, limits = bridge_environment
    monkeypatch.setattr(b, "_available_bytes", lambda path: 3400)
    with pytest.raises(ValueError, match="Insufficient free disk"):
        b.prepare_no_da_bridge(reference, destination, limits=limits)
    assert not destination.exists()


@pytest.mark.parametrize("nested", ["inside", "outside"])
def test_workspace_cannot_contain_or_be_inside_original_archive(
    bridge_environment, nested
):
    reference, _, _, _, calls, limits = bridge_environment
    workspace = reference / "new" if nested == "inside" else reference.parent
    with pytest.raises(ValueError, match="disjoint"):
        b.prepare_no_da_bridge(reference, workspace, limits=limits)
    assert not calls


def test_changed_reference_fails_before_payload(bridge_environment, monkeypatch):
    reference, destination, _, _, _, limits = bridge_environment
    prepared = b.prepare_no_da_bridge(reference, destination, limits=limits)
    monkeypatch.setattr(
        b, "read_reference_feature_ids", lambda path: np.array([181, 179, 101])
    )
    monkeypatch.setattr(
        b, "stage_no_da_source", lambda *args, **kwargs: pytest.fail("payload access")
    )
    with pytest.raises(ValueError, match="Reference IDs changed"):
        b.execute_no_da_bridge(prepared)
    assert not destination.exists()


def test_mutated_preflight_inventory_fails_before_payload(
    bridge_environment, monkeypatch
):
    reference, destination, _, _, _, limits = bridge_environment
    prepared = b.prepare_no_da_bridge(reference, destination, limits=limits)
    monkeypatch.setattr(
        b, "stage_no_da_source", lambda *args, **kwargs: pytest.fail("payload access")
    )
    with pytest.raises(ValueError, match="exactly once"):
        b.execute_no_da_bridge(replace(prepared, snapshots=prepared.snapshots[:-1]))
    assert not destination.exists()


def test_execution_partitions_native_sources_and_passes_exact_order_to_writer(
    bridge_environment, monkeypatch
):
    reference, destination, _, _, _, limits = bridge_environment
    prepared = b.prepare_no_da_bridge(reference, destination, limits=limits)
    staged = []
    progress = []

    def stage(snapshot, native_dir, ids, **kwargs):
        staged.append((snapshot, native_dir))
        return SimpleNamespace(
            config=snapshot.source.config,
            receipt=SimpleNamespace(
                disposition="published" if len(staged) > 1 else "reused_local_only"
            ),
        )

    def materialize(segment, sources, ids, output_path, **kwargs):
        assert len(sources) == 24
        assert [item.config for item in sources] == [
            item.source.config for item in prepared.snapshots
        ]
        assert segment == prepared.segment
        assert output_path == prepared.segment_path
        return SimpleNamespace(path=output_path, disposition="published_segment")

    monkeypatch.setattr(b, "stage_no_da_source", stage)
    monkeypatch.setattr(b, "materialize_no_da_segment", materialize)
    result = b.execute_no_da_bridge(
        prepared, progress=lambda *args: progress.append(args)
    )
    assert result.downloaded_sources == 23
    assert result.reused_sources == 1
    assert result.source_payload_bytes == 2400
    assert len(progress) == 24 and progress[-1][0:2] == (24, 24)
    assert (
        staged[0][1]
        == destination / "native/conus/analysis_assim_no_da/2023-02-01/t01z"
    )
    assert (
        staged[-1][1]
        == destination / "native/conus/analysis_assim_no_da/2023-02-02/t00z"
    )
    assert (reference / "sentinel").read_bytes() == b"original archive"


def test_late_invalid_generation_is_rejected_before_first_payload(
    bridge_environment, monkeypatch
):
    reference, destination, _, _, _, limits = bridge_environment
    prepared = b.prepare_no_da_bridge(reference, destination, limits=limits)
    snapshots = prepared.snapshots[:-1] + (
        replace(prepared.snapshots[-1], generation="invalid"),
    )
    monkeypatch.setattr(
        b, "stage_no_da_source", lambda *args, **kwargs: pytest.fail("payload access")
    )
    with pytest.raises(ValueError, match="generation"):
        b.execute_no_da_bridge(replace(prepared, snapshots=snapshots))
    assert not destination.exists()


def test_failed_source_does_not_publish_segment_or_remove_completed_sources(
    bridge_environment, monkeypatch
):
    reference, destination, _, _, _, limits = bridge_environment
    prepared = b.prepare_no_da_bridge(reference, destination, limits=limits)
    completed = []

    def stage(snapshot, native_dir, ids, **kwargs):
        if len(completed) == 3:
            raise OSError("simulated transfer interruption")
        native_dir.mkdir(parents=True)
        path = native_dir / snapshot.source.filename
        path.write_bytes(b"verified source stand-in")
        completed.append(path)
        return SimpleNamespace(receipt=SimpleNamespace(disposition="published"))

    monkeypatch.setattr(b, "stage_no_da_source", stage)
    monkeypatch.setattr(
        b,
        "materialize_no_da_segment",
        lambda *args, **kwargs: pytest.fail("must not publish"),
    )
    with pytest.raises(OSError, match="transfer interruption"):
        b.execute_no_da_bridge(prepared)
    assert len(completed) == 3 and all(path.is_file() for path in completed)
    assert not prepared.segment_path.exists()
    assert (reference / "sentinel").read_bytes() == b"original archive"
