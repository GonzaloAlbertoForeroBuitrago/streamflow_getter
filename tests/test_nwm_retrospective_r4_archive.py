"""Resource, resume and publication gates for full retrospective acquisition."""

from __future__ import annotations

import io
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from streamflow_getter.nwm.retrospective_bulk import archive as a
from streamflow_getter.nwm.retrospective_bulk.acquire import (
    BlockDownloadPlan,
    SourceObject,
)
from streamflow_getter.nwm.retrospective_bulk.batch import (
    BatchPreflight,
    BatchResult,
    PreparedBlock,
)
from streamflow_getter.nwm.retrospective_bulk.inventory import ArchiveInventory
from streamflow_getter.nwm.retrospective_bulk.materialize import (
    GLOBAL_NAME,
    AssemblyStatus,
)
from streamflow_getter.nwm.retrospective_bulk.planner import (
    SOURCE_METADATA_SHA256,
    SOURCE_ROOT,
    SourceProfile,
)

GIB = 1024**3


@pytest.fixture(scope="module")
def inventory():
    source = SourceProfile(
        SOURCE_METADATA_SHA256, SOURCE_ROOT, 385704, 2776734, 672, 30000, 574, 93
    )
    keys = (
        [f"streamflow/{ti}.{ri}" for ti in range(574) for ri in range(93)]
        + [f"time/{ti}" for ti in range(574)]
        + ["feature_id/0"]
    )
    return ArchiveInventory(
        source,
        tuple(SourceObject(f"{SOURCE_ROOT}/{key}", key, 64, '"etag"') for key in keys),
    )


@pytest.fixture
def harness(tmp_path, monkeypatch, inventory):
    state = SimpleNamespace(
        imported=set(range(571)), published=False, calls=[], fail=None, audit_bad=False
    )
    blocks, global_dir = tmp_path / "blocks", tmp_path / "global"
    monkeypatch.setattr(a, "inspect_archive_inventory", lambda fs: inventory)
    monkeypatch.setattr(a, "load_source_profile", lambda fs: inventory.source)
    monkeypatch.setattr(
        a,
        "_verified_global_receipt_presence",
        lambda root, index, hours: index in state.imported,
    )
    monkeypatch.setattr(
        a.shutil, "disk_usage", lambda path: SimpleNamespace(free=510 * GIB)
    )
    # JSON serialization of 53,957 entries is covered in inventory tests; keep
    # repeated orchestration cases fast while still exercising durable events.
    monkeypatch.setattr(
        a,
        "inventory_document",
        lambda inv: {"objects": ["synthetic"], "source": inv.source.metadata_sha256},
    )

    def status(root):
        return AssemblyStatus(
            len(state.imported),
            574,
            root / f".{GLOBAL_NAME}.partial",
            root / GLOBAL_NAME,
            state.published,
        )

    monkeypatch.setattr(a, "inspect_assembly", status)

    def audit(root):
        state.calls.append(("audit",))
        if state.audit_bad:
            raise RuntimeError("injected existing block SHA-256 mismatch")
        return tuple(sorted(state.imported))

    monkeypatch.setattr(a, "verify_imported_blocks", audit)

    def prepare(
        fs, period, source_dir, parent, *, max_blocks, max_total_gib, max_block_gib
    ):
        index = next(i for i in range(574) if i not in state.imported)
        objects = tuple(
            replace(
                item,
                local_key=f"streamflow/0.{position}"
                if position < 93
                else "time/0"
                if position == 93
                else "feature_id/0",
            )
            for position, item in enumerate(inventory.objects_for_block(index))
        )
        native = BlockDownloadPlan(
            index,
            648 if index == 573 else 672,
            objects,
            {},
            SOURCE_METADATA_SHA256,
            14027,
            inventory.source,
        )
        return BatchPreflight(
            period,
            (PreparedBlock(index, native, "NOT_DOWNLOADED"),),
            tuple(sorted(state.imported)),
            (),
            native.compressed_bytes,
            max_blocks,
            max_total_gib,
            max_block_gib,
            source_dir,
            parent,
            status(parent),
        )

    monkeypatch.setattr(a, "prepare_retrospective_batch", prepare)

    def execute(fs, plan, *, workers):
        index = plan.selected[0].index
        state.calls.append(("download", index, workers))
        if state.fail == index:
            raise OSError("injected transfer failure")
        state.imported.add(index)
        return BatchResult((index,), 95, 0, 1, status(global_dir))

    monkeypatch.setattr(a, "execute_retrospective_batch", execute)

    def finalize(root):
        assert len(state.imported) == 574
        state.calls.append(("finalize",))
        state.published = True
        return status(root)

    monkeypatch.setattr(a, "finalize_full_retrospective", finalize)
    return SimpleNamespace(
        state=state, blocks=blocks, root=global_dir, fs=object(), inventory=inventory
    )


def prepare(h, **controls):
    return a.prepare_retrospective_archive(
        h.fs, h.blocks, h.root, limits=a.ArchiveLimits(**controls)
    )


def journal_events(result):
    return [json.loads(line) for line in result.journal_path.read_text().splitlines()]


def test_preflight_is_read_only_and_sizes_all_remaining_blocks(harness):
    p = prepare(harness)
    assert p.pending == (571, 572, 573)
    assert p.remaining_source_bytes == 3 * 95 * 64
    assert p.required_free_bytes > p.remaining_source_bytes + 50 * GIB
    assert p.capacity_ok and p.budget_ok
    assert not harness.root.exists() and not harness.blocks.exists()
    assert harness.state.calls == []


def test_inventory_counts_retained_feature_copies(inventory):
    assert inventory.archive_bytes == 53957 * 64
    assert inventory.repeated_block_bytes == 574 * 95 * 64


def test_full_acquisition_audits_existing_then_completes_without_auto_publication(
    harness,
):
    p = prepare(harness)
    result = a.execute_retrospective_archive(harness.fs, p)
    assert result.processed == (571, 572, 573)
    assert result.status.completed_blocks == 574 and not result.status.published
    assert result.downloaded_objects == 285
    assert result.stop_reason == "ALL_BLOCKS_ASSEMBLED"
    assert harness.state.calls[0] == ("audit",)
    assert ("finalize",) not in harness.state.calls
    events = journal_events(result)
    assert [e["index"] for e in events if e["event"] == "BLOCK_IMPORTED"] == [
        571,
        572,
        573,
    ]
    assert events[-1]["event"] == "RUN_STOP"
    assert not (harness.root / a.bounded._LOCK_NAME).exists()


def test_explicit_finalization_only_after_full_coverage(harness):
    result = a.execute_retrospective_archive(
        harness.fs, prepare(harness), finalize=True
    )
    assert result.status.published
    assert result.stop_reason == "ARCHIVE_PUBLISHED"
    assert harness.state.calls[-1] == ("finalize",)
    assert [e["event"] for e in journal_events(result)][-2:] == [
        "FINAL_VERIFICATION_START",
        "RUN_STOP",
    ]


def test_low_capacity_blocks_all_payload_transfers(harness, monkeypatch):
    p = prepare(harness)
    monkeypatch.setattr(
        a.shutil, "disk_usage", lambda path: SimpleNamespace(free=49 * GIB)
    )
    with pytest.raises(RuntimeError, match="Full remaining archive needs"):
        a.execute_retrospective_archive(harness.fs, p)
    assert not harness.state.calls
    assert not (harness.root / a.bounded._LOCK_NAME).exists()


def test_too_small_total_source_budget_blocks_all_transfers(harness):
    p = prepare(harness, max_source_gib=0.000001)
    assert not p.budget_ok
    with pytest.raises(RuntimeError, match="exceeds max_source_gib"):
        a.execute_retrospective_archive(harness.fs, p)
    assert not harness.state.calls


def test_corrupt_existing_checkpoint_blocks_new_downloads(harness):
    harness.state.audit_bad = True
    with pytest.raises(RuntimeError, match="SHA-256"):
        a.execute_retrospective_archive(harness.fs, prepare(harness))
    assert harness.state.calls == [("audit",)]
    records = list(harness.root.glob("_archive_runs/*/events.jsonl"))
    assert len(records) == 1
    assert json.loads(records[0].read_text().splitlines()[-1])["event"] == "RUN_ERROR"


def test_failure_stops_and_resume_uses_committed_block_state(harness):
    harness.state.fail = 572
    with pytest.raises(OSError, match="injected"):
        a.execute_retrospective_archive(harness.fs, prepare(harness), finalize=True)
    assert 571 in harness.state.imported
    assert not harness.state.published
    assert not (harness.root / a.bounded._LOCK_NAME).exists()
    harness.state.fail = None
    result = a.execute_retrospective_archive(
        harness.fs, prepare(harness), finalize=True
    )
    assert result.processed == (572, 573)
    assert [call[1] for call in harness.state.calls if call[0] == "download"] == [
        571,
        572,
        572,
        573,
    ]
    assert result.status.published


def test_runtime_checked_between_complete_blocks(harness, monkeypatch):
    clock = {"value": 0.0}
    monkeypatch.setattr(a.time, "monotonic", lambda: clock["value"])

    def report(record):
        if record["event"] == "BLOCK_IMPORTED":
            clock["value"] = 3700

    result = a.execute_retrospective_archive(
        harness.fs, prepare(harness, max_runtime_hours=1), finalize=True, report=report
    )
    assert result.processed == (571,)
    assert result.stop_reason == "RUNTIME_LIMIT"
    assert not result.status.published


def test_stop_file_honoured_between_blocks(harness):
    def report(record):
        if record["event"] == "BLOCK_IMPORTED":
            (harness.root / a.STOP_FILENAME).touch()

    result = a.execute_retrospective_archive(
        harness.fs, prepare(harness), finalize=True, report=report
    )
    assert result.processed == (571,)
    assert result.stop_reason == "STOP_FILE"
    assert (harness.root / a.STOP_FILENAME).exists()


def test_existing_stop_file_does_not_start_download(harness):
    harness.root.mkdir()
    (harness.root / a.STOP_FILENAME).touch()
    with pytest.raises(RuntimeError, match="Stop file exists"):
        a.execute_retrospective_archive(harness.fs, prepare(harness))
    assert not harness.state.calls


def test_lock_conflict_preserves_other_runner_lock(harness):
    lock = harness.root / a.bounded._LOCK_NAME
    lock.mkdir(parents=True)
    with pytest.raises(RuntimeError, match="runner lock"):
        a.execute_retrospective_archive(harness.fs, prepare(harness))
    assert lock.exists()
    assert not harness.state.calls


def test_cross_filesystem_check_precedes_download(harness, monkeypatch):
    def fail(*args):
        raise RuntimeError("different filesystems")

    monkeypatch.setattr(a.bounded, "_require_shared_filesystem", fail)
    with pytest.raises(RuntimeError, match="filesystems"):
        prepare(harness)
    assert not harness.state.calls


def test_already_published_archive_still_rehashes_without_download(harness):
    harness.state.imported = set(range(574))
    harness.state.published = True
    result = a.execute_retrospective_archive(
        harness.fs, prepare(harness), finalize=True
    )
    assert result.processed == ()
    assert result.stop_reason == "ARCHIVE_ALREADY_PUBLISHED"
    assert harness.state.calls == [("audit",)]


def test_complete_unpublished_archive_can_finalize_without_transfer(harness):
    harness.state.imported = set(range(574))
    result = a.execute_retrospective_archive(
        harness.fs, prepare(harness), finalize=True
    )
    assert result.processed == () and result.status.published
    assert harness.state.calls == [("audit",), ("finalize",)]


def test_source_changed_after_inventory_stops_before_audit(harness, monkeypatch):
    p = prepare(harness)
    monkeypatch.setattr(
        a,
        "load_source_profile",
        lambda fs: replace(harness.inventory.source, metadata_sha256="c" * 64),
    )
    with pytest.raises(RuntimeError, match="Source profile changed"):
        a.execute_retrospective_archive(harness.fs, p)
    assert not harness.state.calls


def test_changed_block_etag_stops_before_payload(harness, monkeypatch):
    original = a.prepare_retrospective_batch

    def bad_plan(*args, **kwargs):
        value = original(*args, **kwargs)
        item = value.selected[0]
        obj = replace(item.native.objects[0], etag="new-etag")
        native = replace(item.native, objects=(obj,) + item.native.objects[1:])
        return replace(value, selected=(replace(item, native=native),))

    monkeypatch.setattr(a, "prepare_retrospective_batch", bad_plan)
    with pytest.raises(RuntimeError, match="Source object changed"):
        a.execute_retrospective_archive(harness.fs, prepare(harness))
    assert harness.state.calls == [("audit",)]


def test_inventory_source_refuses_changed_size_before_open(inventory):
    class Source:
        def __init__(self):
            self.invalidated = []
            self.opened = []

        def invalidate_cache(self, key):
            self.invalidated.append(key)

        def info(self, key):
            return {"size": 65, "ETag": '"etag"'}

        def open(self, key, mode):
            self.opened.append(key)
            return io.BytesIO(b"bad")

    fs = Source()
    checked = a._InventorySource(fs, inventory)
    with pytest.raises(RuntimeError, match="Source changed"):
        checked.open(inventory.objects[0].source_key)
    assert fs.invalidated and not fs.opened


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_source_gib", 0),
        ("max_source_gib", float("inf")),
        ("min_free_gib", -1),
        ("min_free_gib", True),
        ("max_runtime_hours", 0),
        ("max_runtime_hours", float("nan")),
        ("workers", 0),
        ("workers", 5),
        ("workers", True),
    ],
)
def test_invalid_resource_controls_are_rejected(field, value):
    with pytest.raises(ValueError):
        a.validate_archive_limits(replace(a.ArchiveLimits(), **{field: value}))
