"""R3b bounded retrospective batch orchestration (offline; no NOAA GETs)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from streamflow_getter.nwm.retrospective_bulk import batch as b
from streamflow_getter.nwm.retrospective_bulk.acquire import (
    BlockDownloadPlan,
    DownloadResult,
    SourceObject,
)
from streamflow_getter.nwm.retrospective_bulk.catalog import CatalogEntry
from streamflow_getter.nwm.retrospective_bulk.materialize import AssemblyStatus, GLOBAL_NAME
from streamflow_getter.nwm.retrospective_bulk.planner import (
    SOURCE_METADATA_SHA256,
    SOURCE_ROOT,
    SourceProfile,
    plan_retrospective_range,
)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    profile = SourceProfile(
        SOURCE_METADATA_SHA256, SOURCE_ROOT, 385704, 2776734, 672, 30000, 574, 93
    )
    period = plan_retrospective_range(
        profile, "2001-03-01T01:00:00Z", "2001-05-24T01:00:00Z"
    )
    assert [x.index for x in period.blocks] == [288, 289, 290]
    blocks_dir = tmp_path / "blocks"
    global_dir = tmp_path / "global"
    calls = []
    sizes = {288: 600 * 1024**2, 289: 700 * 1024**2, 290: 800 * 1024**2}

    def head(_fs, idx):
        calls.append(idx)
        size = sizes[idx]
        return BlockDownloadPlan(
            idx, 672, (SourceObject(f"{SOURCE_ROOT}/streamflow/{idx}.0", "streamflow/0.0", size, "etag"),),
            {}, SOURCE_METADATA_SHA256, 14027, profile,
        )

    monkeypatch.setattr(b, "inspect_native_time_block", head)
    monkeypatch.setattr(b, "inspect_local_catalog", lambda p, directory: tuple(
        CatalogEntry(x.index, Path(directory) / x.store_name, "NOT_DOWNLOADED", "") for x in p.blocks
    ))
    state = {"count": 0, "published": False}

    def inspect(directory):
        return AssemblyStatus(
            state["count"], 574,
            Path(directory) / f".{GLOBAL_NAME}.partial",
            Path(directory) / GLOBAL_NAME,
            state["published"],
        )

    monkeypatch.setattr(b, "inspect_assembly", inspect)
    return period, blocks_dir, global_dir, calls, state, sizes


def create_receipt(global_dir: Path, index: int, hours: int = 672, *, tamper=None):
    receipt = {
        "status": "verified",
        "time_chunk_index": index,
        "hours": hours,
        "source_metadata_sha256": SOURCE_METADATA_SHA256,
        "source_manifest_sha256": "a" * 64,
        "objects": {
            **{f"streamflow/{index}.{r}": {"sha256": "b" * 64, "bytes": 19} for r in range(93)},
            f"time/{index}": {"sha256": "b" * 64, "bytes": 22},
            "feature_id/0": {"sha256": "b" * 64, "bytes": 23},
        },
    }
    if tamper:
        tamper(receipt)
    path = global_dir / f".{GLOBAL_NAME}.partial" / "_block_receipts" / f"{index:04d}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(receipt))
    return path


def test_preflight_selects_first_missing_without_writes(setup):
    period, blocks, global_dir, calls, state, _ = setup
    result = b.prepare_retrospective_batch(object(), period, blocks, global_dir, max_blocks=1)
    assert [x.index for x in result.selected] == [288]
    assert result.pending_unselected == (289, 290)
    assert result.existing_imported == ()
    assert calls == [288]
    assert not blocks.exists() and not global_dir.exists()


def test_preflight_skips_globally_imported_288_without_noaa_head(setup):
    period, blocks, global_dir, calls, state, _ = setup
    create_receipt(global_dir, 288)
    state["count"] = 1
    result = b.prepare_retrospective_batch(object(), period, blocks, global_dir, max_blocks=1)
    assert result.existing_imported == (288,)
    assert tuple(x.index for x in result.selected) == (289,)
    assert result.pending_unselected == (290,)
    assert calls == [289]


def test_two_selected_and_no_hidden_third_head(setup):
    period, blocks, global_dir, calls, state, _ = setup
    result = b.prepare_retrospective_batch(
        object(), period, blocks, global_dir, max_blocks=2, max_total_gib=2.0
    )
    assert tuple(x.index for x in result.selected) == (288, 289)
    assert calls == [288, 289]
    assert result.total_source_bytes == (600 + 700) * 1024**2


def test_budget_refuses_before_download_or_local_write(setup):
    period, blocks, global_dir, calls, state, _ = setup
    with pytest.raises(RuntimeError, match="per-run cap"):
        b.prepare_retrospective_batch(
            object(), period, blocks, global_dir, max_blocks=2, max_total_gib=1.0
        )
    assert not blocks.exists() and not global_dir.exists()


def test_per_block_budget_rejected_before_second_head(setup):
    period, blocks, global_dir, calls, state, _ = setup
    with pytest.raises(RuntimeError, match="max_block_gib"):
        b.prepare_retrospective_batch(
            object(), period, blocks, global_dir, max_blocks=3, max_block_gib=0.5
        )
    assert calls == [288]


@pytest.mark.parametrize("kwargs", [
    {"max_blocks": 0}, {"max_blocks": 5}, {"max_blocks": 1.2}, {"max_blocks": True},
    {"max_total_gib": 0}, {"max_total_gib": 9},
    {"max_total_gib": float("nan")}, {"max_total_gib": float("inf")},
    {"max_block_gib": -1}, {"max_block_gib": float("nan")},
])
def test_invalid_resource_limits_are_rejected(setup, kwargs):
    period, blocks, global_dir, calls, state, _ = setup
    with pytest.raises(ValueError):
        b.prepare_retrospective_batch(object(), period, blocks, global_dir, **kwargs)
    assert calls == []


def test_existing_source_lock_rejected_before_head(setup):
    period, blocks, global_dir, calls, state, _ = setup
    lock = blocks / ".nwm30_chrtout_time_chunk_0288.lock"
    lock.mkdir(parents=True)
    with pytest.raises(RuntimeError, match="lock"):
        b.prepare_retrospective_batch(object(), period, blocks, global_dir)
    assert calls == []


def test_partial_stage_can_continue_via_r3a_verification(setup, monkeypatch):
    period, blocks, global_dir, calls, state, _ = setup
    partial = blocks / ".nwm30_chrtout_time_chunk_0288.partial"
    partial.mkdir(parents=True)
    monkeypatch.setattr(b, "inspect_local_catalog", lambda p, directory: tuple(
        CatalogEntry(x.index, blocks / x.store_name,
                     "REVIEW_REQUIRED" if x.index == 288 else "NOT_DOWNLOADED", "partial")
        for x in p.blocks
    ))
    result = b.prepare_retrospective_batch(object(), period, blocks, global_dir)
    assert result.selected[0].local_status == "PARTIAL_RESUME_R3A_WILL_VALIDATE"


def test_unsafe_source_symlink_rejected(setup, monkeypatch):
    period, blocks, global_dir, calls, state, _ = setup
    blocks.mkdir()
    (blocks / "nwm30_chrtout_time_chunk_0288.zarr").symlink_to(blocks)
    monkeypatch.setattr(b, "inspect_local_catalog", lambda p, directory: tuple(
        CatalogEntry(x.index, blocks / x.store_name,
                     "REVIEW_REQUIRED" if x.index == 288 else "NOT_DOWNLOADED", "symlink")
        for x in p.blocks
    ))
    with pytest.raises(RuntimeError, match="unsafe"):
        b.prepare_retrospective_batch(object(), period, blocks, global_dir)
    assert calls == []


def test_global_receipt_wrong_provenance_fails_closed(setup):
    period, blocks, global_dir, calls, state, _ = setup
    create_receipt(global_dir, 288, tamper=lambda r: r.update(source_metadata_sha256="bad"))
    with pytest.raises(RuntimeError, match="Incompatible"):
        b.prepare_retrospective_batch(object(), period, blocks, global_dir)
    assert calls == []


def test_global_receipt_bad_object_fails_closed(setup):
    period, blocks, global_dir, calls, state, _ = setup
    create_receipt(global_dir, 288, tamper=lambda r: r["objects"]["streamflow/288.0"].update(bytes=0))
    with pytest.raises(RuntimeError, match="Malformed"):
        b.prepare_retrospective_batch(object(), period, blocks, global_dir)


def test_global_receipt_symlink_rejected(setup):
    period, blocks, global_dir, calls, state, _ = setup
    existing = create_receipt(global_dir, 288)
    existing.unlink()
    existing.symlink_to("/tmp/nonexistent-r3b-receipt")
    with pytest.raises(RuntimeError, match="Unsafe"):
        b.prepare_retrospective_batch(object(), period, blocks, global_dir)


def test_all_globally_published_skipped(setup):
    period, blocks, global_dir, calls, state, _ = setup
    state["published"] = True
    state["count"] = 574
    result = b.prepare_retrospective_batch(object(), period, blocks, global_dir)
    assert not result.selected
    assert result.existing_imported == (288, 289, 290)
    assert not calls


def test_execute_fresh_and_imported_in_order(setup, monkeypatch):
    period, blocks, global_dir, calls, state, _ = setup
    preflight = b.prepare_retrospective_batch(object(), period, blocks, global_dir, max_blocks=2)
    actions = []

    def acquire(_fs, native, output, *, workers, max_download_gib):
        actions.append(("acquire", native.index, workers))
        return DownloadResult(Path(output) / native.block_name, 95, 0, native.compressed_bytes, False, 0.2)

    def importing(path, destination):
        idx = int(Path(path).stem.split("_")[-1])
        actions.append(("import", idx, None))
        state["count"] += 1
        return b.inspect_assembly(destination)

    monkeypatch.setattr(b, "acquire_native_time_block", acquire)
    monkeypatch.setattr(b, "import_verified_r1b_block", importing)
    result = b.execute_retrospective_batch(object(), preflight, workers=3)
    assert actions == [("acquire", 288, 3), ("import", 288, None),
                       ("acquire", 289, 3), ("import", 289, None)]
    assert result.processed == (288, 289)
    assert (result.downloaded_objects, result.reused_objects, result.newly_imported) == (190, 0, 2)
    assert state["count"] == 2


def test_execute_failure_stops_before_next_block(setup, monkeypatch):
    period, blocks, global_dir, calls, state, _ = setup
    preflight = b.prepare_retrospective_batch(object(), period, blocks, global_dir, max_blocks=3, max_total_gib=3)
    actions = []

    def acquire(_fs, native, output, *, workers, max_download_gib):
        actions.append(native.index)
        if native.index == 289:
            raise OSError("injected download failure")
        return DownloadResult(Path(output) / native.block_name, 95, 0, native.compressed_bytes, False, 0.1)

    def importing(path, destination):
        state["count"] += 1
        return b.inspect_assembly(destination)

    monkeypatch.setattr(b, "acquire_native_time_block", acquire)
    monkeypatch.setattr(b, "import_verified_r1b_block", importing)
    with pytest.raises(OSError, match="injected"):
        b.execute_retrospective_batch(object(), preflight)
    assert actions == [288, 289]
    assert state["count"] == 1


def test_execute_rejects_global_inventory_change(setup):
    period, blocks, global_dir, calls, state, _ = setup
    preflight = b.prepare_retrospective_batch(object(), period, blocks, global_dir)
    state["count"] = 1
    with pytest.raises(RuntimeError, match="changed"):
        b.execute_retrospective_batch(object(), preflight)


def test_execute_rejects_invalid_workers(setup):
    period, blocks, global_dir, calls, state, _ = setup
    preflight = b.prepare_retrospective_batch(object(), period, blocks, global_dir)
    with pytest.raises(ValueError, match="workers"):
        b.execute_retrospective_batch(object(), preflight, workers=0)


def test_plan_and_preflight_uses_profile_and_date_window(setup, monkeypatch):
    period, blocks, global_dir, calls, state, _ = setup
    monkeypatch.setattr(b, "load_source_profile", lambda fs: period.source)
    result = b.plan_and_preflight(
        object(), "2001-03-01T01:00:00Z", "2001-05-24T01:00:00Z",
        blocks, global_dir, max_blocks=1,
    )
    assert result.period.requested_hours == 84 * 24
    assert result.selected[0].index == 288


def test_final_partial_block_planning_consistent(setup, monkeypatch):
    period, blocks, global_dir, calls, state, _ = setup
    last = plan_retrospective_range(
        period.source, "2023-01-05T01:00:00Z", "2023-02-01T01:00:00Z",
    )
    assert [x.index for x in last.blocks] == [573]
    assert last.blocks[0].hours == 648


class FakeMetadataFS:
    def __init__(self, value: bytes):
        self.value = value

    def info(self, key):
        assert key == f"{SOURCE_ROOT}/.zmetadata"
        return {"size": len(self.value)}

    def open(self, key, mode):
        assert mode == "rb"
        return io.BytesIO(self.value)


def test_metadata_load_bound_rejects_large_object():
    with pytest.raises(RuntimeError, match="1 MiB"):
        b.load_source_profile(FakeMetadataFS(b"x" * (1024**2 + 1)))


def test_metadata_load_rejects_unknown_source():
    with pytest.raises(ValueError, match="SHA-256"):
        b.load_source_profile(FakeMetadataFS(b"{}"))


def test_metadata_load_uses_pinned_parser(monkeypatch):
    blob = b"pinned-metadata"
    sentinel = object()
    monkeypatch.setattr(b, "parse_source_metadata", lambda value: sentinel if value == blob else None)
    assert b.load_source_profile(FakeMetadataFS(blob)) is sentinel
