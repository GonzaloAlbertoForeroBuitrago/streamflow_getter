"""Offline tests for retrospective native time-block planning/catalog inspection."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace

import pytest

from streamflow_getter.nwm.retrospective_bulk import (
    inspect_local_catalog,
    parse_source_metadata,
    plan_retrospective_range,
)
from streamflow_getter.nwm.retrospective_bulk.planner import (
    ORDERED_FEATURE_ID_SHA256,
    SOURCE_METADATA_SHA256,
    SOURCE_ROOT,
    parse_utc_hour,
)


def fake_source_bytes():
    metadata = {
        ".zgroup": {"zarr_format": 2},
        "streamflow/.zarray": {
            "shape": [385704, 2776734], "chunks": [672, 30000],
            "dtype": "<i4", "fill_value": -999900,
            "compressor": {"id": "zstd", "level": 9},
            "filters": None, "dimension_separator": ".",
        },
        "streamflow/.zattrs": {
            "_ARRAY_DIMENSIONS": ["time", "feature_id"], "missing_value": -999900,
            "units": "m3 s-1", "add_offset": 0.0,
            "scale_factor": 0.009999999776482582,
        },
        "time/.zarray": {
            "shape": [385704], "chunks": [672], "dtype": "<i8",
            "filters": None,
        },
        "time/.zattrs": {
            "_ARRAY_DIMENSIONS": ["time"], "units": "hours since 1979-02-01T01:00:00",
            "calendar": "proleptic_gregorian",
        },
        "feature_id/.zarray": {
            "shape": [2776734], "chunks": [2776734], "dtype": "<i8",
            "filters": None,
        },
        "feature_id/.zattrs": {"_ARRAY_DIMENSIONS": ["feature_id"]},
    }
    return (json.dumps({"zarr_consolidated_format": 1, "metadata": metadata})).encode()


@pytest.fixture
def source():
    blob = fake_source_bytes()
    validated = parse_source_metadata(blob, expected_sha256=hashlib.sha256(blob).hexdigest())
    # Tests use constructed metadata while the production planner is pinned to
    # the previously verified NOAA metadata digest.
    return replace(validated, metadata_sha256=SOURCE_METADATA_SHA256)


def test_metadata_fingerprint_is_required():
    with pytest.raises(ValueError, match="SHA-256"):
        parse_source_metadata(fake_source_bytes())


def test_metadata_schema_pins_science_fields():
    blob = fake_source_bytes()
    parsed = json.loads(blob)
    parsed["metadata"]["streamflow/.zarray"]["fill_value"] = 0
    other = json.dumps(parsed).encode()
    with pytest.raises(ValueError, match="layout/encoding"):
        parse_source_metadata(other, expected_sha256=hashlib.sha256(other).hexdigest())


def test_metadata_rejects_oversize():
    with pytest.raises(ValueError, match="size"):
        parse_source_metadata(b"x" * (1024 * 1024 + 1))


def test_metadata_rejects_wrong_version():
    blob = fake_source_bytes()
    parsed = json.loads(blob)
    parsed["zarr_consolidated_format"] = 2
    other = json.dumps(parsed).encode()
    with pytest.raises(ValueError, match="Zarr"):
        parse_source_metadata(other, expected_sha256=hashlib.sha256(other).hexdigest())


def test_sample_block_287(source):
    plan = plan_retrospective_range(
        source, "2001-02-01T01:00:00Z", "2001-03-01T01:00:00Z"
    )
    assert plan.requested_hours == 672
    assert len(plan.blocks) == 1
    b = plan.blocks[0]
    assert (b.index, b.hours, b.requested_hours) == (287, 672, 672)
    assert b.store_name == "nwm30_chrtout_time_chunk_0287.zarr"
    assert (b.first_utc.isoformat(), b.last_utc.isoformat()) == (
        "2001-02-01T01:00:00+00:00", "2001-03-01T00:00:00+00:00"
    )
    assert b.source_object_count == 95
    assert len(plan.batches) == 1


def test_part_day_spans_two_blocks(source):
    plan = plan_retrospective_range(
        source, "2001-03-01T00:00:00Z", "2001-03-01T02:00:00Z"
    )
    assert [b.index for b in plan.blocks] == [287, 288]
    assert [b.requested_hours for b in plan.blocks] == [1, 1]
    assert plan.source_hours_to_acquire == 1344


def test_short_single_hour(source):
    plan = plan_retrospective_range(
        source, "1979-02-01T01:00:00Z", "1979-02-01T02:00:00Z"
    )
    assert len(plan.blocks) == 1
    assert plan.blocks[0].requested_hours == 1
    assert plan.source_hours_to_acquire == 672


def test_full_source_last_partial_block(source):
    plan = plan_retrospective_range(
        source, "2023-01-31T23:00:00Z", "2023-02-01T01:00:00Z"
    )
    assert [b.index for b in plan.blocks] == [573]
    assert plan.blocks[0].hours == 648
    assert plan.blocks[0].requested_hours == 2
    assert plan.blocks[0].last_utc.isoformat() == "2023-02-01T00:00:00+00:00"


def test_full_source_batched(source):
    plan = plan_retrospective_range(
        source, "1979-02-01T01:00:00Z", "2023-02-01T01:00:00Z", batch_blocks=32
    )
    assert len(plan.blocks) == 574
    assert len(plan.batches) == 18
    assert max(len(batch.blocks) for batch in plan.batches) == 32
    assert sum(b.requested_hours for b in plan.blocks) == 385704
    assert sum(b.hours for b in plan.blocks) == 385704
    assert plan.blocks[-1].hours == 648
    assert len({b.index for b in plan.blocks}) == 574


@pytest.mark.parametrize("start,end", [
    ("1979-02-01T00:00:00Z", "1979-02-02T00:00:00Z"),
    ("2023-02-01T00:00:00Z", "2023-02-01T02:00:00Z"),
    ("2000-01-02", "2000-01-01"),
    ("2000-01-01", "2000-01-01"),
])
def test_reject_out_of_bounds_or_empty(source, start, end):
    with pytest.raises(ValueError, match="nonempty"):
        plan_retrospective_range(source, start, end)


@pytest.mark.parametrize("date", [
    "2001-01-01T00:30:00Z", "2001-01-01T00:00:01Z", "2001-01-01T00:00:00",
    "2001-01-01T00:00:00-06:00", "yesterday", "",
])
def test_reject_bad_time(date):
    with pytest.raises(ValueError):
        parse_utc_hour(date)


@pytest.mark.parametrize("value", [0, 33, -1, True, 4.5])
def test_reject_bad_batch_size(source, value):
    with pytest.raises(ValueError, match="batch_blocks"):
        plan_retrospective_range(source, "2001-01-01", "2001-02-01", batch_blocks=value)


def sample_plan(source):
    return plan_retrospective_range(source, "2001-02-01T01:00:00Z", "2001-03-01T01:00:00Z")


def good_manifest(plan):
    block = plan.blocks[0]
    objects = {f"streamflow/0.{i}": {} for i in range(plan.source.reach_chunk_count)}
    objects["time/0"] = {}
    objects["feature_id/0"] = {}
    return {
        "status": "complete",
        "source_root": f"s3://{SOURCE_ROOT}",
        "source_consolidated_metadata_sha256": SOURCE_METADATA_SHA256,
        "source_chunk_time_index": block.index,
        "source_chunk_time_shape": block.hours,
        "source_reach_shape": 2776734,
        "ordered_feature_id_sha256": ORDERED_FEATURE_ID_SHA256,
        "first_utc": block.first_utc.isoformat(),
        "last_utc": block.last_utc.isoformat(),
        "variables": ["feature_id", "streamflow", "time"],
        "objects": objects,
    }


def write_catalog_entry(tmp_path, plan, manifest):
    dest = tmp_path / plan.blocks[0].store_name
    dest.mkdir()
    (dest / "_source_manifest.json").write_text(json.dumps(manifest))
    (dest / ".zmetadata").write_text("{}")
    return dest


def test_catalog_missing_is_safe(source, tmp_path):
    record, = inspect_local_catalog(sample_plan(source), tmp_path)
    assert record.status == "NOT_DOWNLOADED"
    assert not record.path.exists()


def test_catalog_matching_manifest_is_not_verified(source, tmp_path):
    plan = sample_plan(source)
    write_catalog_entry(tmp_path, plan, good_manifest(plan))
    record, = inspect_local_catalog(plan, tmp_path)
    assert record.status == "MANIFEST_MATCH_UNVERIFIED"
    assert "not rechecked" in record.reason


def test_catalog_changed_manifest_is_rejected(source, tmp_path):
    plan = sample_plan(source)
    manifest = good_manifest(plan)
    manifest["source_chunk_time_index"] = 999
    write_catalog_entry(tmp_path, plan, manifest)
    record, = inspect_local_catalog(plan, tmp_path)
    assert record.status == "REVIEW_REQUIRED"


def test_catalog_partial_dir_is_rejected(source, tmp_path):
    plan = sample_plan(source)
    write_catalog_entry(tmp_path, plan, good_manifest(plan))
    (tmp_path / ".nwm30_chrtout_time_chunk_0287.partial").mkdir()
    record, = inspect_local_catalog(plan, tmp_path)
    assert record.status == "REVIEW_REQUIRED"


def test_catalog_stale_lock_is_rejected(source, tmp_path):
    plan = sample_plan(source)
    (tmp_path / ".nwm30_chrtout_time_chunk_0287.lock").mkdir()
    record, = inspect_local_catalog(plan, tmp_path)
    assert record.status == "REVIEW_REQUIRED"


def test_catalog_wrong_object_list_is_rejected(source, tmp_path):
    plan = sample_plan(source)
    manifest = good_manifest(plan)
    manifest["objects"].pop("streamflow/0.46")
    write_catalog_entry(tmp_path, plan, manifest)
    record, = inspect_local_catalog(plan, tmp_path)
    assert record.status == "REVIEW_REQUIRED"


def test_catalog_rejects_symlink(source, tmp_path):
    plan = sample_plan(source)
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / plan.blocks[0].store_name).symlink_to(real, target_is_directory=True)
    record, = inspect_local_catalog(plan, tmp_path)
    assert record.status == "REVIEW_REQUIRED"
