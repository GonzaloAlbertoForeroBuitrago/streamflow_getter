"""Real native-source and compressed-Zarr tests for the bounded segment writer."""

from __future__ import annotations

import hashlib
import io
import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import numpy as np
import pytest
import xarray as xr
from numcodecs import Zstd
from test_nwm_retrospective_continuation_audit import _source

from streamflow_getter import nwm_bulk
from streamflow_getter.nwm.retrospective_bulk import continuation_plan as plan_module
from streamflow_getter.nwm.retrospective_bulk import continuation_store as module
from streamflow_getter.nwm.retrospective_bulk.continuation_plan import (
    iter_no_da_sources,
    plan_no_da_continuation,
)
from streamflow_getter.nwm.retrospective_bulk.continuation_sources import (
    NoDASourceSnapshot,
    stage_no_da_source,
)
from streamflow_getter.nwm.retrospective_bulk.continuation_store import (
    inspect_no_da_segment,
    materialize_no_da_segment,
    required_segment_disk_bytes,
    verify_no_da_chunk,
)


class _Response(io.BytesIO):
    status = 200

    def __init__(self, url, blob, generation, etag):
        super().__init__(blob)
        self.url = url
        self.headers = {
            "Content-Length": str(len(blob)),
            "x-goog-generation": generation,
            "ETag": etag,
            "Content-Encoding": "identity",
        }

    def geturl(self):
        return self.url


@pytest.fixture
def tiny_segment_inputs(tmp_path, monkeypatch, request):
    """Keep the real 2023 seam and 672-hour grid; use only five reference IDs."""
    ids = np.array([101, 179, 181, 183, 185], dtype="<i8")
    digest = hashlib.sha256(ids.tobytes()).hexdigest()
    for target in (module, plan_module):
        monkeypatch.setattr(target, "SOURCE_REACHES", len(ids))
        monkeypatch.setattr(target, "REACHES_PER_CHUNK", 3)
    monkeypatch.setattr(module, "ORDERED_FEATURE_ID_SHA256", digest)
    hours = getattr(request, "param", 2)
    start = plan_module.CONTINUATION_START_UTC
    segment = plan_no_da_continuation(
        start.isoformat(), (start + timedelta(hours=hours)).isoformat(), max_segments=1
    ).segments[0]
    source_ids = (4800002, 185, 101, 4800004, 181, 179, 4800003, 183, 4800001)
    expected = np.array(
        [[0, -999900, 708 + i, 1000 + i, i] for i in range(hours)], dtype="<i4"
    )
    replies = {}
    calls = []

    def transport(request, **kwargs):
        calls.append(request.full_url)
        blob, generation, etag = replies[request.full_url]
        return _Response(request.full_url, blob, generation, etag)

    monkeypatch.setattr(nwm_bulk, "urlopen", transport)
    staged = []
    for index, hour in enumerate(iter_no_da_sources(segment)):
        original_dir = tmp_path / "original" / hour.config.date
        original_dir.mkdir(parents=True, exist_ok=True)
        by_id = dict(zip(ids, expected[index], strict=True))

        def changes(dataset, by_id=by_id):
            dataset["streamflow"].values[:] = [
                by_id.get(identifier, 999) for identifier in source_ids
            ]

        original = _source(original_dir, hour.config, ids=source_ids, changes=changes)
        blob = original.read_bytes()
        snapshot = NoDASourceSnapshot(
            hour, str(12345 + index), len(blob), f'"etag-{index}"'
        )
        replies[snapshot.pinned_url] = (blob, snapshot.generation, snapshot.etag)
        staged.append(
            stage_no_da_source(snapshot, tmp_path / "staged" / hour.config.date, ids)
        )

    def forbidden_network(*args, **kwargs):
        raise AssertionError("Segment materialization must not request remote data")

    monkeypatch.setattr(nwm_bulk, "urlopen", forbidden_network)
    return SimpleNamespace(
        segment=segment,
        staged=tuple(staged),
        reference_ids=ids,
        output=tmp_path / "segments" / "bridge.zarr",
        expected_raw=expected,
        source_ids=source_ids,
        download_calls=calls,
        root=tmp_path,
    )


@pytest.fixture
def tiny_segment_store(tiny_segment_inputs):
    inputs = tiny_segment_inputs
    receipt = materialize_no_da_segment(
        inputs.segment,
        inputs.staged,
        inputs.reference_ids,
        inputs.output,
        min_free_bytes=0,
    )
    return SimpleNamespace(**vars(inputs), receipt=receipt, path=receipt.path)


def test_real_raw_projection_preserves_fill_zero_and_four_extra_ids(tiny_segment_store):
    fixture = tiny_segment_store
    receipt = fixture.receipt
    assert receipt.disposition == "published_segment"
    assert receipt.feature_count == 5
    assert receipt.global_block_index == 573
    assert receipt.offset_in_global_block == 648
    assert receipt.target_chunks == (672, 3)
    with xr.open_zarr(
        receipt.path,
        consolidated=True,
        chunks=None,
        decode_cf=False,
        mask_and_scale=False,
    ) as dataset:
        assert dataset.streamflow.dims == ("time", "feature_id")
        assert dataset.streamflow.shape == (2, 5)
        assert dataset.streamflow.dtype == np.dtype("int32")
        np.testing.assert_array_equal(dataset.streamflow.values, fixture.expected_raw)
        np.testing.assert_array_equal(dataset.feature_id.values, fixture.reference_ids)
        np.testing.assert_array_equal(dataset.time.values, [385704, 385705])
        assert dataset.streamflow.attrs["scale_factor"] == 0.009999999776482582
    for provenance in receipt.sources:
        assert provenance.reported_nwm_version == "v2.2"
        assert provenance.scheduled_operational_version == "2.1"
        assert provenance.version_discrepancy is True
        assert provenance.reference_to_valid_minutes == 180
        assert provenance.source_feature_count == 9
        assert provenance.extra_source_ids == (4800002, 4800004, 4800003, 4800001)
    with xr.open_zarr(receipt.path, consolidated=True, chunks=None) as decoded:
        assert decoded.streamflow.values[0, 0] == 0
        assert np.isnan(decoded.streamflow.values[0, 1])
    assert (
        inspect_no_da_segment(
            receipt.path, fixture.reference_ids, verify_chunks=True
        ).sources
        == receipt.sources
    )


@pytest.mark.parametrize("tiny_segment_inputs", [24], indirect=True)
def test_full_first_24_hour_segment_has_no_648_row_prefix(tiny_segment_store):
    fixture = tiny_segment_store
    assert fixture.receipt.hours == 24
    assert fixture.receipt.end_exclusive_utc.isoformat() == "2023-02-02T01:00:00+00:00"
    raw = Zstd(level=9).decode(verify_no_da_chunk(fixture.receipt, "streamflow/0.1"))
    physical = np.frombuffer(raw, dtype="<i4").reshape(672, 3)
    np.testing.assert_array_equal(physical[:24, :2], fixture.expected_raw[:, 3:])
    assert np.all(physical[24:, :] == -999900)
    assert np.all(physical[:, 2] == -999900)
    assert len(fixture.receipt.sources) == 24
    assert fixture.receipt.sources[0].valid_time_utc == "2023-02-01T01:00:00Z"
    assert fixture.receipt.sources[-1].valid_time_utc == "2023-02-02T00:00:00Z"


def test_reuse_checks_all_chunks_and_retains_exact_source_generations(
    tiny_segment_store,
):
    fixture = tiny_segment_store
    before = {
        p.relative_to(fixture.path): p.read_bytes()
        for p in fixture.path.rglob("*")
        if p.is_file()
    }
    reused = materialize_no_da_segment(
        fixture.segment,
        fixture.staged,
        fixture.reference_ids,
        fixture.output,
        min_free_bytes=0,
    )
    assert reused.disposition == "reused_segment"
    assert reused.manifest_sha256 == fixture.receipt.manifest_sha256
    assert before == {
        p.relative_to(fixture.path): p.read_bytes()
        for p in fixture.path.rglob("*")
        if p.is_file()
    }
    (fixture.path / "streamflow/0.1").write_bytes(b"damaged")
    with pytest.raises(ValueError, match="object size mismatch"):
        materialize_no_da_segment(
            fixture.segment,
            fixture.staged,
            fixture.reference_ids,
            fixture.output,
            min_free_bytes=0,
        )
    assert (fixture.path / "streamflow/0.1").read_bytes() == b"damaged"


def test_missing_or_duplicate_hour_is_rejected_before_destination_creation(
    tiny_segment_inputs,
):
    fixture = tiny_segment_inputs
    for sources in (fixture.staged[:1], (fixture.staged[0], fixture.staged[0])):
        with pytest.raises(ValueError, match="per segment hour|planned hour"):
            materialize_no_da_segment(
                fixture.segment,
                sources,
                fixture.reference_ids,
                fixture.output,
                min_free_bytes=0,
            )
        assert not fixture.output.parent.exists()


def test_forged_audit_and_source_encoding_cannot_bypass_revalidation(
    tiny_segment_inputs,
):
    fixture = tiny_segment_inputs
    forged = replace(
        fixture.staged[0],
        audit=replace(fixture.staged[0].audit, encoding_matches_reference=False),
    )
    with pytest.raises(ValueError, match="audit differs"):
        materialize_no_da_segment(
            fixture.segment,
            (forged, fixture.staged[1]),
            fixture.reference_ids,
            fixture.output,
            min_free_bytes=0,
        )
    assert not fixture.output.parent.exists()
    import h5netcdf

    with h5netcdf.File(fixture.staged[0].receipt.path, "a") as source:
        source.variables["streamflow"].attrs["scale_factor"] = np.float32(0.02)
    with pytest.raises((ValueError, FileExistsError), match="SHA-256"):
        materialize_no_da_segment(
            fixture.segment,
            fixture.staged,
            fixture.reference_ids,
            fixture.output,
            min_free_bytes=0,
        )
    assert not fixture.output.parent.exists()


def test_reference_and_segment_forgery_fail_before_file_access(tiny_segment_inputs):
    fixture = tiny_segment_inputs
    with pytest.raises(ValueError, match="canonical retrospective network"):
        materialize_no_da_segment(
            fixture.segment, (), fixture.reference_ids[::-1], fixture.output
        )
    with pytest.raises(ValueError, match="validated plan"):
        required_segment_disk_bytes(replace(fixture.segment, offset_in_global_block=0))
    assert not fixture.output.parent.exists()


def test_writer_rejects_more_than_24_hours():
    segment = plan_no_da_continuation(
        "2023-02-02T01:00:00Z", "2023-02-03T02:00:00Z"
    ).segments[0]
    with pytest.raises(ValueError, match="1..24 hours"):
        required_segment_disk_bytes(segment)


@pytest.mark.parametrize("reserve", [True, -1, 1.5])
def test_disk_reserve_must_be_nonnegative_integer(tiny_segment_inputs, reserve):
    with pytest.raises(ValueError, match="min_free_bytes"):
        required_segment_disk_bytes(tiny_segment_inputs.segment, min_free_bytes=reserve)


def test_disk_reservation_covers_raw_and_padded_compressed_chunks(
    tiny_segment_inputs, monkeypatch
):
    fixture = tiny_segment_inputs
    required = required_segment_disk_bytes(fixture.segment, min_free_bytes=17)
    assert required > fixture.expected_raw.nbytes + 2 * 672 * 3 * 4
    assert required - required_segment_disk_bytes(fixture.segment) == 17
    monkeypatch.setattr(
        module.shutil, "disk_usage", lambda path: SimpleNamespace(free=required - 18)
    )
    with pytest.raises(OSError, match="Insufficient disk space"):
        materialize_no_da_segment(
            fixture.segment,
            fixture.staged,
            fixture.reference_ids,
            fixture.output,
            min_free_bytes=0,
        )
    assert not fixture.output.exists()
    assert list(fixture.output.parent.iterdir()) == []


def test_sync_failure_removes_only_own_partial_and_never_publishes(
    tiny_segment_inputs, monkeypatch
):
    fixture = tiny_segment_inputs
    fixture.output.parent.mkdir()
    unrelated = fixture.output.parent / ".some_other_run.partial"
    unrelated.mkdir()
    (unrelated / "marker").write_text("keep")

    def fail_sync(fd):
        raise OSError("injected fsync failure")

    monkeypatch.setattr(module.os, "fsync", fail_sync)
    with pytest.raises(OSError, match="injected fsync failure"):
        materialize_no_da_segment(
            fixture.segment,
            fixture.staged,
            fixture.reference_ids,
            fixture.output,
            min_free_bytes=0,
        )
    assert not fixture.output.exists()
    assert list(fixture.output.parent.iterdir()) == [unrelated]
    assert (unrelated / "marker").read_text() == "keep"


def test_source_mutation_during_raw_read_is_not_published(
    tiny_segment_inputs, monkeypatch
):
    fixture = tiny_segment_inputs
    actual = module.project_raw_streamflow

    def tamper(raw, alignment):
        projected = actual(raw, alignment)
        with fixture.staged[0].receipt.path.open("ab") as file:
            file.write(b"changed after metadata audit")
        return projected

    monkeypatch.setattr(module, "project_raw_streamflow", tamper)
    with pytest.raises(ValueError, match="changed while reading"):
        materialize_no_da_segment(
            fixture.segment,
            fixture.staged,
            fixture.reference_ids,
            fixture.output,
            min_free_bytes=0,
        )
    assert not fixture.output.exists()
    assert list(fixture.output.parent.iterdir()) == []


def test_destination_lock_and_retrospective_path_are_never_overwritten(
    tiny_segment_inputs,
):
    fixture = tiny_segment_inputs
    fixture.output.parent.mkdir()
    lock = fixture.output.with_name(f".{fixture.output.name}.lock")
    lock.mkdir()
    with pytest.raises(RuntimeError, match="segment lock"):
        materialize_no_da_segment(
            fixture.segment,
            fixture.staged,
            fixture.reference_ids,
            fixture.output,
            min_free_bytes=0,
        )
    assert lock.exists()
    assert not fixture.output.exists()
    retrospective = fixture.root / module.GLOBAL_NAME
    retrospective.mkdir()
    marker = retrospective / "keep"
    marker.write_bytes(b"original retrospective")
    for destination in (retrospective, retrospective / "bad.zarr"):
        with pytest.raises(ValueError, match="retrospective or another Zarr"):
            materialize_no_da_segment(
                fixture.segment,
                fixture.staged,
                fixture.reference_ids,
                destination,
                min_free_bytes=0,
            )
    assert list(retrospective.iterdir()) == [marker]
    assert marker.read_bytes() == b"original retrospective"


def test_inspection_hashes_only_selected_flows_unless_full_requested(
    tiny_segment_store,
):
    fixture = tiny_segment_store
    (fixture.path / "streamflow/0.1").write_bytes(b"corrupt selected later")
    descriptor = inspect_no_da_segment(fixture.path, fixture.reference_ids)
    assert verify_no_da_chunk(descriptor, "streamflow/0.0")
    with pytest.raises(ValueError, match="object size mismatch"):
        verify_no_da_chunk(descriptor, "streamflow/0.1")
    with pytest.raises(ValueError, match="object size mismatch"):
        inspect_no_da_segment(fixture.path, fixture.reference_ids, verify_chunks=True)


def test_coordinate_hash_and_completion_inventory_are_mandatory(tiny_segment_store):
    fixture = tiny_segment_store
    original = (fixture.path / "time/0").read_bytes()
    (fixture.path / "time/0").write_bytes(b"bad time")
    with pytest.raises(ValueError, match="object size mismatch"):
        inspect_no_da_segment(fixture.path, fixture.reference_ids)
    (fixture.path / "time/0").write_bytes(original)
    manifest = json.loads(fixture.receipt.manifest_path.read_bytes())
    manifest["objects"].pop("streamflow/0.1")
    fixture.receipt.manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="inventory is incomplete"):
        inspect_no_da_segment(fixture.path, fixture.reference_ids)
    with pytest.raises(ValueError, match="manifest changed"):
        verify_no_da_chunk(fixture.receipt, "streamflow/0.0")


def test_coordinate_physical_shape_is_checked_even_with_updated_checksum(
    tiny_segment_store,
):
    fixture = tiny_segment_store
    short = Zstd(level=9).encode(np.array([385704, 385705], dtype="<i8"))
    (fixture.path / "time/0").write_bytes(short)
    manifest = json.loads(fixture.receipt.manifest_path.read_bytes())
    manifest["objects"]["time/0"] = {
        "bytes": len(short),
        "sha256": hashlib.sha256(short).hexdigest(),
    }
    fixture.receipt.manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(
        ValueError, match="coordinate chunk has the wrong physical shape"
    ):
        inspect_no_da_segment(fixture.path, fixture.reference_ids)


def test_unrelated_existing_destination_is_preserved(tiny_segment_inputs):
    fixture = tiny_segment_inputs
    fixture.output.mkdir(parents=True)
    marker = fixture.output / "unrelated.txt"
    marker.write_bytes(b"preserve this directory")
    with pytest.raises(ValueError, match="regular non-symlink file"):
        materialize_no_da_segment(
            fixture.segment,
            fixture.staged,
            fixture.reference_ids,
            fixture.output,
            min_free_bytes=0,
        )
    assert list(fixture.output.iterdir()) == [marker]
    assert marker.read_bytes() == b"preserve this directory"


def test_each_hourly_raw_vector_is_loaded_once(tiny_segment_inputs, monkeypatch):
    fixture = tiny_segment_inputs
    original = xr.DataArray.values
    read_shapes = []

    def counted_values(array):
        if array.name == "streamflow":
            read_shapes.append(array.shape)
        return original.fget(array)

    monkeypatch.setattr(xr.DataArray, "values", property(counted_values))
    materialize_no_da_segment(
        fixture.segment,
        fixture.staged,
        fixture.reference_ids,
        fixture.output,
        min_free_bytes=0,
    )
    assert read_shapes == [(9,)] * fixture.segment.logical_hours


def test_published_provenance_rejects_reference_after_valid_time(tiny_segment_store):
    fixture = tiny_segment_store
    manifest = json.loads(fixture.receipt.manifest_path.read_bytes())
    manifest["sources"][0]["reference_time_utc"] = "2023-02-01T02:00:00Z"
    manifest["sources"][0]["reference_to_valid_minutes"] = -60
    fixture.receipt.manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="Physical reference time"):
        inspect_no_da_segment(fixture.path, fixture.reference_ids)
