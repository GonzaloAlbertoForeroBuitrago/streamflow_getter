"""R3c offline orchestration tests; never connect to NOAA or download flow chunks."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from streamflow_getter.nwm.retrospective_bulk import batch as b
from streamflow_getter.nwm.retrospective_bulk import runner as r
from streamflow_getter.nwm.retrospective_bulk.acquire import BlockDownloadPlan, SourceObject
from streamflow_getter.nwm.retrospective_bulk.catalog import CatalogEntry
from streamflow_getter.nwm.retrospective_bulk.materialize import AssemblyStatus, GLOBAL_NAME
from streamflow_getter.nwm.retrospective_bulk.planner import (
    SOURCE_METADATA_SHA256,
    SOURCE_ROOT,
    SourceProfile,
)

START = "2001-04-26T01:00:00Z"
END = "2001-07-19T01:00:00Z"
MIB = 1024**2
GIB = 1024**3


def make_receipt(directory: Path, index: int):
    record = {
        "status": "verified",
        "time_chunk_index": index,
        "hours": 672,
        "source_metadata_sha256": SOURCE_METADATA_SHA256,
        "source_manifest_sha256": "a" * 64,
        "objects": {
            **{f"streamflow/{index}.{ri}": {"sha256": "b" * 64, "bytes": 23} for ri in range(93)},
            f"time/{index}": {"sha256": "b" * 64, "bytes": 20},
            "feature_id/0": {"sha256": "b" * 64, "bytes": 21},
        },
    }
    path = directory / f".{GLOBAL_NAME}.partial" / "_block_receipts" / f"{index:04d}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


@pytest.fixture
def setup(tmp_path, monkeypatch):
    profile = SourceProfile(
        SOURCE_METADATA_SHA256, SOURCE_ROOT, 385704, 2776734, 672, 30000, 574, 93
    )
    blocks = tmp_path / "blocks"
    global_dir = tmp_path / "global"
    calls: list[tuple] = []
    sizes = {290: 750 * MIB, 291: 800 * MIB, 292: 900 * MIB}
    state = {"count": 0, "published": False, "fail": None}

    monkeypatch.setattr(r, "load_source_profile", lambda fs: profile)

    def head(fs, index):
        calls.append(("HEAD", index))
        return BlockDownloadPlan(
            index, 672,
            (SourceObject(f"{SOURCE_ROOT}/streamflow/{index}.0", "streamflow/0.0", sizes[index], "etag"),),
            {}, SOURCE_METADATA_SHA256, 14027, profile,
        )

    monkeypatch.setattr(b, "inspect_native_time_block", head)
    monkeypatch.setattr(b, "inspect_local_catalog", lambda period, directory: tuple(
        CatalogEntry(block.index, Path(directory) / block.store_name, "NOT_DOWNLOADED", "")
        for block in period.blocks
    ))

    def inspect(directory):
        return AssemblyStatus(
            state["count"], 574,
            Path(directory) / f".{GLOBAL_NAME}.partial",
            Path(directory) / GLOBAL_NAME,
            state["published"],
        )

    monkeypatch.setattr(r, "inspect_assembly", inspect)
    monkeypatch.setattr(b, "inspect_assembly", inspect)

    def execute(fs, selected, *, workers, report=None):
        assert len(selected.selected) == 1
        index = selected.selected[0].index
        calls.append(("EXECUTE", index, workers))
        if state["fail"] == index:
            raise OSError(f"injected failure at {index}")
        make_receipt(global_dir, index)
        state["count"] += 1
        return b.BatchResult((index,), 95, 0, 1, inspect(global_dir))

    monkeypatch.setattr(r, "execute_retrospective_batch", execute)
    return {
        "profile": profile, "blocks": blocks, "global": global_dir,
        "state": state, "calls": calls, "sizes": sizes, "fs": object(),
    }


def preview(setup, limits=None, *, start=START, end=END):
    return r.prepare_retrospective_run(
        setup["fs"], start, end, setup["blocks"], setup["global"],
        limits=limits,
    )


def test_read_only_preview_one_head_and_no_writes(setup):
    p = preview(setup)
    assert p.next_block_index == 290
    assert len(p.period.blocks) == 3
    assert p.next_batch.pending_unselected == (291, 292)
    assert p.next_batch.total_source_bytes == 750 * MIB
    assert setup["calls"] == [("HEAD", 290)]
    assert not setup["global"].exists()
    assert not setup["blocks"].exists()


def test_requested_hours_support_partial_window(setup):
    p = preview(setup, start="2001-04-26T04:00:00Z", end="2001-04-27T00:00:00Z")
    assert len(p.period.blocks) == 1
    assert p.period.blocks[0].requested_hours == 20
    assert p.next_block_index == 290


def test_execute_one_bounded_block(setup):
    p = preview(setup)
    result = r.execute_retrospective_run(setup["fs"], p)
    assert result.processed == (290,)
    assert result.initial_global_blocks == 0
    assert result.final_global_blocks == 1
    assert result.required_global_blocks == 574
    assert result.reserved_source_bytes == 750 * MIB
    assert result.downloaded_objects == 95
    assert result.stop_reason == "BLOCK_LIMIT"
    assert not result.global_published
    assert not (setup["global"] / r._LOCK_NAME).exists()
    assert [(item[0], item[1]) for item in setup["calls"] if item[0] == "EXECUTE"] == [("EXECUTE", 290)]


def test_execute_multiple_in_chronological_order(setup):
    limits = r.RunnerLimits(max_new_blocks=3, max_total_gib=3.0)
    p = preview(setup, limits)
    calls = []
    result = r.execute_retrospective_run(setup["fs"], p, report=lambda *a: calls.append(a))
    assert result.processed == (290, 291, 292)
    assert result.stop_reason == "BLOCK_LIMIT"
    assert result.reserved_source_bytes == 2450 * MIB
    assert result.final_global_blocks == 3
    assert [x[0] for x in calls] == [290, 291, 292]
    assert not (setup["global"] / r._LOCK_NAME).exists()


def test_conservative_cumulative_budget_stops_before_second_transfer(setup):
    limits = r.RunnerLimits(max_new_blocks=3, max_total_gib=1.0)
    p = preview(setup, limits)
    result = r.execute_retrospective_run(setup["fs"], p)
    assert result.processed == (290,)
    assert result.stop_reason == "SOURCE_BUDGET_LIMIT"
    assert result.reserved_source_bytes == 750 * MIB
    assert [x[1] for x in setup["calls"] if x[0] == "EXECUTE"] == [290]


def test_budget_too_small_stops_without_any_transfer(setup):
    limits = r.RunnerLimits(max_new_blocks=3, max_total_gib=0.5)
    p = preview(setup, limits)
    result = r.execute_retrospective_run(setup["fs"], p)
    assert result.processed == ()
    assert result.stop_reason == "SOURCE_BUDGET_LIMIT"
    assert setup["state"]["count"] == 0
    assert not (setup["global"] / r._LOCK_NAME).exists()


def test_existing_receipt_is_skipped_and_download_next(setup):
    make_receipt(setup["global"], 290)
    setup["state"]["count"] = 1
    p = preview(setup)
    assert p.next_block_index == 291
    result = r.execute_retrospective_run(setup["fs"], p)
    assert result.processed == (291,)
    assert result.initial_global_blocks == 1
    assert result.final_global_blocks == 2
    assert [x[1] for x in setup["calls"] if x[0] == "EXECUTE"] == [291]


def test_run_resume_after_crash_in_later_block(setup):
    limits = r.RunnerLimits(max_new_blocks=3, max_total_gib=3.0)
    setup["state"]["fail"] = 291
    with pytest.raises(OSError, match="injected failure"):
        r.execute_retrospective_run(setup["fs"], preview(setup, limits))
    assert setup["state"]["count"] == 1
    assert not (setup["global"] / r._LOCK_NAME).exists()
    setup["state"]["fail"] = None
    result = r.execute_retrospective_run(setup["fs"], preview(setup, limits))
    assert result.processed == (291, 292)
    assert result.stop_reason == "REQUESTED_RANGE_COMPLETE"
    assert setup["state"]["count"] == 3
    assert [x[1] for x in setup["calls"] if x[0] == "EXECUTE"] == [290, 291, 291, 292]


def test_final_requested_range_complete_without_data_download(setup):
    for idx in (290, 291, 292):
        make_receipt(setup["global"], idx)
    setup["state"]["count"] = 3
    p = preview(setup)
    assert p.next_block_index is None
    result = r.execute_retrospective_run(setup["fs"], p)
    assert result.stop_reason == "REQUESTED_RANGE_COMPLETE"
    assert result.processed == ()
    assert result.final_global_blocks == 3
    assert not any(x[0] == "EXECUTE" for x in setup["calls"])


def test_runtime_limit_checked_between_blocks(setup, monkeypatch):
    limits = r.RunnerLimits(max_new_blocks=3, max_total_gib=3, max_runtime_minutes=0.02)
    clock = {"now": 0.0}
    monkeypatch.setattr(r.time, "monotonic", lambda: clock["now"])
    p = preview(setup, limits)

    def report(*_):
        clock["now"] = 2.0

    result = r.execute_retrospective_run(setup["fs"], p, report=report)
    assert result.processed == (290,)
    assert result.stop_reason == "RUNTIME_LIMIT"


def test_stale_runner_lock_fails_closed(setup):
    p = preview(setup)
    lock = setup["global"] / r._LOCK_NAME
    lock.mkdir(parents=True)
    with pytest.raises(RuntimeError, match="runner lock"):
        r.execute_retrospective_run(setup["fs"], p)
    assert lock.is_dir()
    assert not any(x[0] == "EXECUTE" for x in setup["calls"])


def test_global_assembler_lock_fails_before_source_heads(setup):
    lock = setup["global"] / f".{GLOBAL_NAME}.lock"
    lock.mkdir(parents=True)
    with pytest.raises(RuntimeError, match="Global assembly lock"):
        preview(setup)
    assert not setup["calls"]


def test_low_disk_space_aborts_before_transfer_and_releases_lock(setup, monkeypatch):
    p = preview(setup)
    from collections import namedtuple
    Disk = namedtuple("Disk", "total used free")
    monkeypatch.setattr(r.shutil, "disk_usage", lambda path: Disk(100 * GIB, 100 * GIB - 1, 1))
    with pytest.raises(RuntimeError, match="disk headroom"):
        r.execute_retrospective_run(setup["fs"], p)
    assert not any(x[0] == "EXECUTE" for x in setup["calls"])
    assert not (setup["global"] / r._LOCK_NAME).exists()


def test_cross_filesystem_rejected_before_transfer(setup, monkeypatch):
    p = preview(setup)
    monkeypatch.setattr(r, "_require_shared_filesystem", lambda *args: (_ for _ in ()).throw(RuntimeError("different filesystem")))
    with pytest.raises(RuntimeError, match="different filesystem"):
        r.execute_retrospective_run(setup["fs"], p)
    assert not any(x[0] == "EXECUTE" for x in setup["calls"])


def test_changed_source_metadata_fails_closed_before_transfer(setup, monkeypatch):
    p = preview(setup)
    monkeypatch.setattr(r, "load_source_profile", lambda fs: replace(setup["profile"], total_hours=99))
    with pytest.raises(RuntimeError, match="changed"):
        r.execute_retrospective_run(setup["fs"], p)
    assert not any(x[0] == "EXECUTE" for x in setup["calls"])
    assert not (setup["global"] / r._LOCK_NAME).exists()


def test_bad_receipt_is_not_silently_skipped(setup):
    receipt = make_receipt(setup["global"], 290)
    record = json.loads(receipt.read_text())
    record["source_metadata_sha256"] = "wrong"
    receipt.write_text(json.dumps(record))
    with pytest.raises(RuntimeError, match="Incompatible global block receipt"):
        preview(setup)
    assert not any(x[0] == "EXECUTE" for x in setup["calls"])


def test_published_global_has_no_work(setup):
    setup["state"].update(count=574, published=True)
    p = preview(setup)
    assert not p.next_batch.selected
    result = r.execute_retrospective_run(setup["fs"], p)
    assert result.stop_reason == "REQUESTED_RANGE_COMPLETE"
    assert result.global_published
    assert not any(x[0] == "EXECUTE" for x in setup["calls"])


def test_preview_tampering_rejected(setup):
    p = preview(setup)
    other = replace(p, global_dir=setup["blocks"])
    with pytest.raises(ValueError, match="destinations differ"):
        r.execute_retrospective_run(setup["fs"], other)
    assert not any(x[0] == "EXECUTE" for x in setup["calls"])


@pytest.mark.parametrize("changes", [
    {"max_new_blocks": 0}, {"max_new_blocks": 9}, {"max_new_blocks": True},
    {"max_new_blocks": 1.5}, {"workers": 0}, {"workers": 5}, {"workers": True},
    {"max_total_gib": 0}, {"max_total_gib": 17}, {"max_total_gib": float("inf")},
    {"max_total_gib": float("nan")}, {"max_block_gib": 9},
    {"max_block_gib": -1}, {"max_runtime_minutes": 0},
    {"max_runtime_minutes": 241}, {"min_free_gib": 0},
    {"min_free_gib": 2000}, {"min_free_gib": float("nan")},
])
def test_invalid_controls_fail_before_source_reads(setup, changes):
    limits = replace(r.RunnerLimits(), **changes)
    with pytest.raises((ValueError, TypeError)):
        preview(setup, limits)
    assert not setup["calls"]


def test_invalid_controls_type():
    with pytest.raises(TypeError):
        r.validate_runner_limits(object())


def test_no_large_automatic_publish_interface():
    assert not hasattr(r, "finalize_full_retrospective")
    assert r._MAX_NEW_BLOCKS == 8
