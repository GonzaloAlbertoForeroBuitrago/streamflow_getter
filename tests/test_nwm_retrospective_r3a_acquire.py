"""Offline R3a transfer safety tests (fake S3, no NOAA download)."""
from __future__ import annotations

import hashlib
import io
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from streamflow_getter.nwm.retrospective_bulk import acquire as a
from streamflow_getter.nwm.retrospective_bulk.planner import (
    HOURS_PER_BLOCK,
    SOURCE_HOURS,
    SOURCE_METADATA_SHA256,
    SOURCE_REACHES,
    SOURCE_ROOT,
    SourceProfile,
)


class FakeS3:
    def __init__(self, objects):
        self.objects = dict(objects)
        self.changed = set()
        self.opens = []
        self.fail_on = None

    def info(self, key):
        blob = self.objects[key]
        etag = hashlib.sha256(blob).hexdigest()[:16]
        if key in self.changed:
            etag = 'changed-' + etag
        return {'size': len(blob), 'ETag': etag}

    def open(self, key, mode):
        assert mode == 'rb'
        self.opens.append(key)
        if key == self.fail_on:
            raise OSError('injected network fault')
        return io.BytesIO(self.objects[key])


@pytest.fixture
def tiny(monkeypatch, tmp_path):
    # Contract uses real source dimensions and index range. The small fake
    # stream contents test download mechanics; R2b tests cover science.
    profile = SourceProfile(
        metadata_sha256=SOURCE_METADATA_SHA256,
        source_root=SOURCE_ROOT,
        total_hours=SOURCE_HOURS,
        reach_count=SOURCE_REACHES,
        hours_per_block=HOURS_PER_BLOCK,
        reaches_per_chunk=30_000,
        time_block_count=574,
        reach_chunk_count=93,
    )
    idx = 288
    objects = {}
    entries = []
    for source, local in a._relative_keys(idx, 93):
        key = f'{SOURCE_ROOT}/{source}'
        blob = f'compressed-native-{source}'.encode()
        objects[key] = blob
        entries.append(a.SourceObject(key, local, len(blob), hashlib.sha256(blob).hexdigest()[:16]))
    plan = a.BlockDownloadPlan(
        index=idx,
        hours=672,
        objects=tuple(entries),
        metadata={
            '.zgroup': {'zarr_format': 2},
            '.zattrs': {},
            **{f'{name}/.zarray': {'shape': [SOURCE_HOURS, SOURCE_REACHES] if name=='streamflow' else [SOURCE_HOURS] if name=='time' else [SOURCE_REACHES], 'chunks': [672,30000] if name=='streamflow' else [672] if name=='time' else [SOURCE_REACHES]}
               for name in ('streamflow','time','feature_id')},
            **{f'{name}/.zattrs': {'_ARRAY_DIMENSIONS': ['time', 'feature_id'] if name=='streamflow' else [name]}
               for name in ('streamflow','time','feature_id')},
        },
        source_metadata_sha256=SOURCE_METADATA_SHA256,
        source_metadata_bytes=14027,
        source_profile=profile,
    )
    fs = FakeS3(objects)
    monkeypatch.setattr(a, '_validate_flow_samples', lambda stage, plan: None)
    monkeypatch.setattr(a, '_validate_local_zarr', lambda stage, plan: None)
    def verify_stage(path):
        manifest = json.loads((path / '_source_manifest.json').read_text())
        assert manifest['status'] == 'complete'
        assert manifest['source_chunk_time_index'] == 288
        for obj in plan.objects:
            assert (path / obj.local_key).read_bytes() == objects[obj.source_key]
    monkeypatch.setattr(a, 'verify_r1b_block', verify_stage)
    return plan, fs, tmp_path / 'blocks'


def run(tiny, *, workers=2):
    plan, fs, dest = tiny
    return a.acquire_native_time_block(fs, plan, dest, workers=workers)


def test_validates_plan_before_filesystem_writes(tiny):
    plan, fs, dest = tiny
    with pytest.raises(ValueError, match='Unsupported'):
        a.acquire_native_time_block(fs, replace(plan, index=999), dest)
    assert not dest.exists()


def test_rejects_worker_and_budget(tiny):
    plan, fs, dest = tiny
    with pytest.raises(ValueError, match='workers'):
        a.acquire_native_time_block(fs, plan, dest, workers=0)
    with pytest.raises(RuntimeError, match='maximum'):
        a.acquire_native_time_block(fs, plan, dest, max_download_gib=1e-12)
    assert not dest.exists()


def test_native_transfer_publishes_only_after_receipts(tiny):
    plan, fs, dest = tiny
    result = run(tiny)
    assert result.downloaded == 95
    assert result.reused == 0
    assert result.already_published is False
    assert result.path.exists()
    assert not (dest / '.nwm30_chrtout_time_chunk_0288.partial').exists()
    assert not (dest / '.nwm30_chrtout_time_chunk_0288.lock').exists()
    assert len(list((result.path / '_receipts').glob('*.json'))) == 95
    assert (result.path / '.zmetadata').exists()


def test_full_published_store_reuse_does_not_redownload(tiny):
    first = run(tiny)
    fs = tiny[1]
    before = len(fs.opens)
    next_result = run(tiny)
    assert first.path == next_result.path
    assert next_result.downloaded == 0 and next_result.reused == 95
    assert next_result.already_published
    assert len(fs.opens) == before


def test_failure_does_not_publish_and_preserves_verified_partial(tiny):
    plan, fs, dest = tiny
    fs.fail_on = plan.objects[10].source_key
    with pytest.raises(OSError, match='injected'):
        run(tiny, workers=1)
    stage = dest / '.nwm30_chrtout_time_chunk_0288.partial'
    assert stage.exists()
    assert not (dest / plan.block_name).exists()
    assert not (dest / '.nwm30_chrtout_time_chunk_0288.lock').exists()
    fs.fail_on = None
    result = run(tiny, workers=1)
    assert result.path.exists() and result.downloaded < 95 and result.reused > 0


def test_orphan_object_without_receipt_rejected(tiny):
    plan, fs, dest = tiny
    stage = dest / '.nwm30_chrtout_time_chunk_0288.partial'
    (stage / 'streamflow').mkdir(parents=True)
    (stage / 'streamflow/0.0').write_bytes(fs.objects[plan.objects[0].source_key])
    with pytest.raises(RuntimeError, match='Missing required file'):
        run(tiny, workers=1)
    assert not (dest / plan.block_name).exists()


def test_orphan_receipt_without_object_rejected(tiny):
    plan, fs, dest = tiny
    stage = dest / '.nwm30_chrtout_time_chunk_0288.partial'
    (stage / '_receipts').mkdir(parents=True)
    (stage / '_receipts/streamflow_0.0.json').write_text('{}')
    with pytest.raises(RuntimeError, match='receipt changed'):
        run(tiny, workers=1)


def test_source_changed_during_transfer_rejected(tiny):
    plan, fs, dest = tiny
    original = fs.open
    def mutate_open(key, mode):
        fs.changed.add(key)
        return original(key, mode)
    fs.open = mutate_open
    with pytest.raises(RuntimeError, match='changed during transfer'):
        run(tiny, workers=1)
    assert not (dest / plan.block_name).exists()


def test_existing_data_corruption_fails_closed(tiny):
    result = run(tiny)
    p = result.path / 'streamflow/0.17'
    p.write_bytes(b'not-same')
    with pytest.raises(RuntimeError, match='SHA-256'):
        run(tiny)


def test_existing_stale_lock_not_removed(tiny):
    plan, fs, dest = tiny
    dest.mkdir()
    lock = dest / '.nwm30_chrtout_time_chunk_0288.lock'
    lock.mkdir()
    with pytest.raises(RuntimeError, match='lock'):
        run(tiny)
    assert lock.exists()


def test_symlink_stage_rejected(tiny):
    plan, fs, dest = tiny
    dest.mkdir()
    outside = dest / 'outside'
    outside.mkdir()
    (dest / '.nwm30_chrtout_time_chunk_0288.partial').symlink_to(outside)
    with pytest.raises(RuntimeError, match='real directory'):
        run(tiny)
    assert not any(outside.iterdir())


def test_symlink_target_rejected(tiny):
    plan, fs, dest = tiny
    dest.mkdir()
    outside = dest / 'outside'
    outside.mkdir()
    (dest / plan.block_name).symlink_to(outside)
    with pytest.raises(RuntimeError, match='real directory'):
        run(tiny)


def test_malformed_receipt_rejected(tiny):
    result = run(tiny)
    receipt = result.path / '_receipts/streamflow_0.46.json'
    data = json.loads(receipt.read_text())
    data['source_etag'] = 'fake'
    receipt.write_text(json.dumps(data))
    with pytest.raises(RuntimeError, match='receipt changed'):
        run(tiny)


def test_native_metadata_subset_excludes_coordinate_references(tiny):
    plan, fs, dest = tiny
    meta = dict(plan.metadata)
    attrs = {'coordinates': 'latitude longitude', 'grid_mapping': 'crs', 'units': 'm3 s-1'}
    meta['streamflow/.zattrs'] = attrs
    modified = replace(plan, metadata=meta)
    subset = a._local_metadata(modified)['metadata']
    assert 'coordinates' not in subset['streamflow/.zattrs']
    assert 'grid_mapping' not in subset['streamflow/.zattrs']
    assert subset['streamflow/.zattrs']['units'] == 'm3 s-1'


def test_final_partial_time_block_has_648_hours(tiny):
    plan, fs, dest = tiny
    last = replace(plan, index=573, hours=648)
    first = last.first_utc
    assert (last.last_utc - first).total_seconds() / 3600 == 647
    assert a._local_metadata(last)['metadata']['time/.zarray']['shape'] == [648]
    assert a._local_metadata(last)['metadata']['streamflow/.zarray']['shape'][0] == 648


def test_no_empty_etags_in_plan(tiny):
    plan, fs, dest = tiny
    with pytest.raises(ValueError, match='object'):
        a._check_plan(replace(plan, objects=(replace(plan.objects[0], etag=''),) + plan.objects[1:]))


def test_rejects_symlink_object_during_reuse(tiny):
    plan, fs, dest = tiny
    result = run(tiny)
    path = result.path / 'streamflow/0.23'
    path.unlink()
    path.symlink_to(result.path / 'streamflow/0.22')
    with pytest.raises(RuntimeError, match='no symlink'):
        run(tiny)


def test_no_new_data_on_plan_only(tiny):
    # Inspection itself is side-effect free. Source metadata parsing and S3
    # HEAD tests already live in the R0/R2a audits.
    plan, fs, dest = tiny
    a._check_plan(plan)
    assert not dest.exists()
    assert not fs.opens


def test_preflight_rejects_out_of_bounds_without_s3_access(tiny):
    plan, fs, dest = tiny
    for index in (-1, 574, True, 1.5):
        with pytest.raises(ValueError, match='time_index'):
            a.inspect_native_time_block(fs, index)
    assert not fs.opens
    assert not dest.exists()


def test_preflight_rejects_malformed_source_metadata(tiny):
    plan, fs, dest = tiny
    fs.objects[f'{SOURCE_ROOT}/.zmetadata'] = b'not-a-pinned-source'
    with pytest.raises(ValueError, match='source|metadata'):
        a.inspect_native_time_block(fs, 288)
    assert not dest.exists()


def test_preflight_rejects_missing_s3_etag(tiny, monkeypatch):
    plan, fs, dest = tiny
    fs.objects[f'{SOURCE_ROOT}/.zmetadata'] = b'{"metadata": {}}'
    monkeypatch.setattr(a, 'parse_source_metadata', lambda data: plan.source_profile)
    original = fs.info
    def without_etag(key):
        result = original(key)
        if key.endswith('/streamflow/288.0'):
            result.pop('ETag')
        return result
    fs.info = without_etag
    with pytest.raises(RuntimeError, match='ETag'):
        a.inspect_native_time_block(fs, 288)
    assert not dest.exists()


def test_preflight_head_only_for_discharge(tiny, monkeypatch):
    plan, fs, dest = tiny
    metakey = f'{SOURCE_ROOT}/.zmetadata'
    fs.objects[metakey] = b'{"metadata": {}}'
    monkeypatch.setattr(a, 'parse_source_metadata', lambda data: plan.source_profile)
    result = a.inspect_native_time_block(fs, 288)
    assert result.compressed_bytes == plan.compressed_bytes
    assert len(result.objects) == 95
    assert fs.opens == [metakey]
    assert not dest.exists()
