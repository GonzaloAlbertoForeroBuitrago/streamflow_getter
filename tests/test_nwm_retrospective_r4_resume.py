"""Recovery at the completed-manifest/publication boundary; no NOAA access."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

import pytest

from streamflow_getter.nwm.retrospective_bulk import acquire as a
from streamflow_getter.nwm.retrospective_bulk.planner import (
    SOURCE_HOURS,
    SOURCE_METADATA_SHA256,
    SOURCE_REACHES,
    SOURCE_ROOT,
    SourceProfile,
)


class FakeSource:
    def __init__(self, blobs):
        self.blobs = blobs
        self.opens = []
        self.events = []
        self.cached = {}
        self.changed = set()

    def info(self, key):
        self.events.append(("info", key))
        if key not in self.cached:
            blob = self.blobs[key]
            etag = hashlib.sha256(blob).hexdigest()
            if key in self.changed:
                etag = "changed-" + etag
            self.cached[key] = {"size": len(blob), "ETag": etag}
        return dict(self.cached[key])

    def invalidate_cache(self, key):
        self.events.append(("invalidate", key))
        self.cached.pop(key, None)

    def open(self, key, mode):
        assert mode == "rb"
        self.opens.append(key)
        return io.BytesIO(self.blobs[key])


@pytest.fixture
def interrupted(tmp_path, monkeypatch):
    profile = SourceProfile(
        SOURCE_METADATA_SHA256,
        SOURCE_ROOT,
        SOURCE_HOURS,
        SOURCE_REACHES,
        672,
        30000,
        574,
        93,
    )
    blobs = {}
    items = []
    for remote, local in a._relative_keys(288, 93):
        key = f"{SOURCE_ROOT}/{remote}"
        data = f"native bytes for {remote}".encode()
        blobs[key] = data
        items.append(
            a.SourceObject(key, local, len(data), hashlib.sha256(data).hexdigest())
        )
    metadata = {".zgroup": {"zarr_format": 2}, ".zattrs": {}}
    for name in ("streamflow", "time", "feature_id"):
        metadata[f"{name}/.zarray"] = {"shape": [1]}
        metadata[f"{name}/.zattrs"] = {}
    plan = a.BlockDownloadPlan(
        288,
        672,
        tuple(items),
        metadata,
        SOURCE_METADATA_SHA256,
        14027,
        profile,
    )
    fs = FakeSource(blobs)
    destination = tmp_path / "blocks"
    checks = []
    monkeypatch.setattr(
        a, "verify_r1b_block", lambda path: checks.append(("science", path))
    )
    monkeypatch.setattr(
        a, "_validate_local_zarr", lambda path, plan: checks.append(("zarr", path))
    )
    monkeypatch.setattr(
        a, "_validate_flow_samples", lambda path, plan: checks.append(("samples", path))
    )
    real_rename = a.os.rename

    def interrupt_rename(source, target):
        assert (Path(source) / "_source_manifest.json").is_file()
        raise OSError("injected interruption before final rename")

    monkeypatch.setattr(a.os, "rename", interrupt_rename)
    with pytest.raises(OSError, match="injected interruption"):
        a.acquire_native_time_block(fs, plan, destination, workers=1)
    monkeypatch.setattr(a.os, "rename", real_rename)
    stage = destination / ".nwm30_chrtout_time_chunk_0288.partial"
    assert stage.is_dir()
    assert not (destination / plan.block_name).exists()
    assert not (destination / ".nwm30_chrtout_time_chunk_0288.lock").exists()
    return plan, fs, destination, stage, checks


def test_complete_stage_resumes_without_rewriting_counters_or_redownloading(
    interrupted,
):
    plan, fs, destination, stage, checks = interrupted
    manifest_before = (stage / "_source_manifest.json").read_bytes()
    old = json.loads(manifest_before)
    assert old["downloaded_count"] == 95
    assert old["reused_count"] == 0
    opens_before = tuple(fs.opens)
    checks.clear()

    resumed = a.acquire_native_time_block(fs, plan, destination, workers=1)

    assert resumed.downloaded == 0 and resumed.reused == 95
    assert resumed.already_published is False
    assert tuple(fs.opens) == opens_before
    assert (resumed.path / "_source_manifest.json").read_bytes() == manifest_before
    assert not stage.exists()
    assert {kind for kind, _ in checks} == {"science", "zarr", "samples"}
    assert all(path == stage for _, path in checks)

    reused = a.acquire_native_time_block(fs, plan, destination, workers=1)
    assert reused.already_published is True
    assert reused.downloaded == 0 and reused.reused == 95
    assert tuple(fs.opens) == opens_before
    assert (reused.path / "_source_manifest.json").read_bytes() == manifest_before


@pytest.mark.parametrize(
    "failure", ["payload", "receipt", "manifest", "manifest_symlink"]
)
def test_complete_stage_corruption_is_preserved_and_not_published(interrupted, failure):
    plan, fs, destination, stage, _ = interrupted
    if failure == "payload":
        path = stage / plan.objects[0].local_key
        path.write_bytes(b"x" * path.stat().st_size)
    elif failure == "receipt":
        path = a._receipt_path(stage, plan.objects[0])
        receipt = json.loads(path.read_bytes())
        receipt["source_etag"] = "incorrect"
        path.write_text(json.dumps(receipt))
    else:
        path = stage / "_source_manifest.json"
        if failure == "manifest":
            manifest = json.loads(path.read_bytes())
            manifest["source_chunk_time_index"] = 289
            path.write_text(json.dumps(manifest))
        else:
            saved = stage / "saved_manifest.json"
            path.rename(saved)
            path.symlink_to(saved)
    opens_before = tuple(fs.opens)
    with pytest.raises(RuntimeError):
        a.acquire_native_time_block(fs, plan, destination, workers=1)
    assert stage.is_dir()
    assert not (destination / plan.block_name).exists()
    assert tuple(fs.opens) == opens_before
    assert not (destination / ".nwm30_chrtout_time_chunk_0288.lock").exists()


def test_source_post_transfer_check_invalidates_cached_metadata(tmp_path):
    key = f"{SOURCE_ROOT}/streamflow/288.0"
    fs = FakeSource({key: b"compressed bytes"})
    original = fs.info(key)
    item = a.SourceObject(key, "streamflow/0.0", original["size"], original["ETag"])
    fs.changed.add(key)
    assert fs.info(key)["ETag"] == item.etag  # Deliberately stale HEAD result.

    with pytest.raises(RuntimeError, match="changed during transfer"):
        a._transfer_object(fs, tmp_path, item, SOURCE_METADATA_SHA256)

    assert fs.events[-2:] == [("invalidate", key), ("info", key)]
    assert not (tmp_path / item.local_key).exists()
    assert not a._receipt_path(tmp_path, item).exists()


def test_completed_stage_scientific_recheck_failure_keeps_stage(
    interrupted, monkeypatch
):
    plan, fs, destination, stage, _ = interrupted

    def reject_science(path):
        assert path == stage
        raise RuntimeError("scientific coordinate check failed")

    monkeypatch.setattr(a, "verify_r1b_block", reject_science)
    with pytest.raises(RuntimeError, match="scientific coordinate"):
        a.acquire_native_time_block(fs, plan, destination, workers=1)
    assert stage.is_dir()
    assert not (destination / plan.block_name).exists()


def test_target_appearing_during_resume_is_not_replaced(interrupted, monkeypatch):
    plan, fs, destination, stage, _ = interrupted
    final = destination / plan.block_name

    def concurrent_target(path, current_plan):
        assert path == stage and current_plan == plan
        final.mkdir()
        (final / "keep.txt").write_text("preserve concurrent target")

    monkeypatch.setattr(a, "_validate_flow_samples", concurrent_target)
    with pytest.raises(RuntimeError, match="Destination appeared"):
        a.acquire_native_time_block(fs, plan, destination, workers=1)
    assert stage.is_dir()
    assert (final / "keep.txt").read_text() == "preserve concurrent target"
