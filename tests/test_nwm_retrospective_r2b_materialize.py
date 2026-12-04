"""R2b local-only fail-closed assembly tests with a six-hour fake archive.

The synthetic coordinate decoder uses raw bytes so these tests do not need
NOAA or a 650 MiB network fixture. The real Mac R1b integration exercises the
actual numcodecs Zstd decoder, manifests, and published native block.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import numpy as np
import pytest

from streamflow_getter.nwm.retrospective_bulk import materialize as m
from streamflow_getter.nwm.retrospective_bulk.planner import FIRST_UTC


def _write_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True))


@pytest.fixture
def tiny(monkeypatch, tmp_path):
    ids = np.array([101, 179, 181, 183, 185], dtype="<i8")
    layout = replace(
        m._NWM30,
        hours=6,
        reaches=5,
        time_chunk=4,
        reach_chunk=3,
        source_metadata_sha="a" * 64,
        feature_id_sha=hashlib.sha256(ids.tobytes()).hexdigest(),
        source_root="fake/noaa/zarr/chrtout.zarr",
    )
    monkeypatch.setattr(m, "_NWM30", layout)
    def raw_decode(path, name, descriptor):
        return np.frombuffer((path / name / "0").read_bytes(), dtype=descriptor["dtype"])
    monkeypatch.setattr(m, "_decode_coordinate", raw_decode)
    source = tmp_path / "published"
    source.mkdir()
    dest = tmp_path / "global"
    return layout, ids, source, dest


def source_block(tiny, index: int, *, tamper=None) -> Path:
    layout, ids, root, _ = tiny
    hours = layout.hours_in(index)
    path = root / f"block_{index}"
    path.mkdir()
    def desc(shape, chunks, dtype, fill=None):
        return {
            "zarr_format": 2, "shape": shape, "chunks": chunks,
            "dtype": dtype, "compressor": {"id": "zstd", "level": 9},
            "fill_value": fill, "filters": None, "order": "C",
        }
    meta = {
        ".zgroup": {"zarr_format": 2}, ".zattrs": {},
        "streamflow/.zarray": desc([hours,5], [4,3], "<i4", -999900),
        "streamflow/.zattrs": {
            "_ARRAY_DIMENSIONS": ["time","feature_id"],
            "units": "m3 s-1", "missing_value": -999900,
            "scale_factor": 0.009999999776482582, "add_offset": 0.0,
        },
        "time/.zarray": desc([hours], [4], "<i8"),
        "time/.zattrs": {"_ARRAY_DIMENSIONS": ["time"],
                         "units": "hours since 1979-02-01T01:00:00",
                         "calendar": "proleptic_gregorian"},
        "feature_id/.zarray": desc([5], [5], "<i8"),
        "feature_id/.zattrs": {"_ARRAY_DIMENSIONS": ["feature_id"]},
    }
    _write_json(path / ".zmetadata", {"zarr_consolidated_format":1, "metadata":meta})
    values = np.arange(12, dtype="<i4").tobytes()
    times = np.array([index*4 + j for j in range(4)],dtype="<i8").tobytes()
    data = {"streamflow/0.0": values,
            "streamflow/0.1": values,
            "time/0": times,
            "feature_id/0": ids.tobytes()}
    records = {}
    for local, blob in data.items():
        output = path / local
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(blob)
        original = (f"streamflow/{index}.{local.split('.')[-1]}" if local.startswith("streamflow/")
                    else f"time/{index}" if local.startswith("time/") else "feature_id/0")
        rec = {"source_key": f"{layout.source_root}/{original}",
               "source_etag": f"etag-{index}",
               "source_metadata_sha256": layout.source_metadata_sha,
               "compressed_bytes": len(blob),
               "sha256": hashlib.sha256(blob).hexdigest()}
        records[local] = rec
        _write_json(path / "_receipts" / f"{local.replace('/', '_')}.json", rec)
    begin = FIRST_UTC + timedelta(hours=index*4)
    manifest = {
        "status":"complete",
        "source_root": f"s3://{layout.source_root}",
        "source_consolidated_metadata_sha256":layout.source_metadata_sha,
        "source_chunk_time_index":index,
        "source_chunk_time_shape":hours,
        "source_reach_shape":layout.reaches,
        "first_utc":begin.isoformat(),
        "last_utc":(begin+timedelta(hours=hours-1)).isoformat(),
        "ordered_feature_id_sha256":layout.feature_id_sha,
        "variables":["feature_id","streamflow","time"],
        "compressed_object_bytes":sum(len(b) for b in data.values()),
        "objects":records,
    }
    if tamper:
        tamper(manifest)
    _write_json(path / "_source_manifest.json", manifest)
    return path


def test_preflight_does_not_create_destination(tiny):
    source = source_block(tiny, 0)
    result = m.verify_r1b_block(source)
    assert result.index == 0
    assert result.object_count == 4
    assert result.global_metadata["metadata"]["streamflow/.zarray"]["shape"] == [6, 5]
    assert not tiny[3].exists()


def test_single_import_is_private_and_hardlinked(tiny):
    source = source_block(tiny, 0)
    status = m.import_verified_r1b_block(source, tiny[3])
    assert (status.completed_blocks, status.required_blocks, status.published) == (1, 2, False)
    assert not status.output_path.exists()
    assert not (status.staging_path / ".zmetadata").exists()
    assert os.stat(source / "streamflow/0.0").st_ino == os.stat(
        status.staging_path / "streamflow/0.0").st_ino
    assert m.inspect_assembly(tiny[3]).completed_blocks == 1


def test_resume_same_block_and_no_duplicate(tiny):
    source = source_block(tiny, 0)
    m.import_verified_r1b_block(source, tiny[3])
    result = m.import_verified_r1b_block(source, tiny[3])
    assert result.completed_blocks == 1


def test_finalize_rejects_incomplete(tiny):
    source = source_block(tiny, 0)
    m.import_verified_r1b_block(source, tiny[3])
    with pytest.raises(RuntimeError, match="incomplete"):
        m.finalize_full_retrospective(tiny[3])
    assert not (tiny[3] / m.GLOBAL_NAME).exists()


def test_final_publish_all_blocks(tiny):
    first = source_block(tiny, 0)
    second = source_block(tiny, 1)
    m.import_verified_r1b_block(first, tiny[3])
    st = m.import_verified_r1b_block(second, tiny[3])
    assert st.completed_blocks == 2 and not st.published
    final = m.finalize_full_retrospective(tiny[3])
    assert final.published and final.completed_blocks == 2
    data = json.loads((final.output_path / ".zmetadata").read_text())
    assert data["metadata"]["streamflow/.zarray"]["shape"] == [6, 5]
    assert data["metadata"]["time/.zarray"]["shape"] == [6]
    assert (final.output_path / "streamflow/1.1").exists()
    assert (final.output_path / "time/1").exists()
    assert not final.staging_path.exists()


def test_modified_compressed_object_rejected(tiny):
    path = source_block(tiny, 0)
    (path / "streamflow/0.1").write_bytes(b"corrupt!")
    with pytest.raises(RuntimeError, match="SHA-256"):
        m.verify_r1b_block(path)
    assert not tiny[3].exists()


def test_missing_source_receipt_rejected(tiny):
    path = source_block(tiny, 0)
    (path / "_receipts/streamflow_0.0.json").unlink()
    with pytest.raises(RuntimeError, match="Missing required object"):
        m.verify_r1b_block(path)


def test_wrong_network_id_manifest_rejected(tiny):
    path = source_block(tiny, 0, tamper=lambda a: a.update(ordered_feature_id_sha256="bad"))
    with pytest.raises(RuntimeError, match="network mismatch"):
        m.verify_r1b_block(path)


def test_wrong_time_index_rejected(tiny):
    path = source_block(tiny, 1)
    raw = np.array([0,1,2,3], dtype="<i8").tobytes()
    (path / "time/0").write_bytes(raw)
    manifest = json.loads((path / "_source_manifest.json").read_text())
    rec = manifest["objects"]["time/0"]
    rec["sha256"] = hashlib.sha256(raw).hexdigest()
    (path / "_source_manifest.json").write_text(json.dumps(manifest))
    _write_json(path / "_receipts/time_0.json", rec)
    with pytest.raises(RuntimeError, match="UTC hour coordinates"):
        m.verify_r1b_block(path)


def test_symlink_source_file_rejected(tiny):
    path = source_block(tiny, 0)
    (path / "streamflow/0.0").unlink()
    (path / "streamflow/0.0").symlink_to(path / "time/0")
    with pytest.raises(RuntimeError, match="no symlinks"):
        m.verify_r1b_block(path)


def test_stage_orphan_conflict_rejected(tiny):
    path = source_block(tiny, 0)
    status = m.import_verified_r1b_block(path, tiny[3])
    (status.staging_path / "_block_receipts/0000.json").unlink()
    (status.staging_path / "streamflow/0.0").unlink()
    (status.staging_path / "streamflow/0.0").write_bytes(b"wrong bytes")
    with pytest.raises(RuntimeError, match="conflicts"):
        m.import_verified_r1b_block(path, tiny[3])
    assert not status.output_path.exists()


def test_orphan_matching_chunk_resumes(tiny):
    path = source_block(tiny, 0)
    status = m.import_verified_r1b_block(path, tiny[3])
    (status.staging_path / "_block_receipts/0000.json").unlink()
    resumed = m.import_verified_r1b_block(path, tiny[3])
    assert resumed.completed_blocks == 1


def test_source_metadata_mismatch_between_blocks(tiny):
    a = source_block(tiny, 0)
    b = source_block(tiny, 1)
    m.import_verified_r1b_block(a, tiny[3])
    zmeta = json.loads((b / ".zmetadata").read_text())
    zmeta["metadata"][".zattrs"]["other"] = "changed"
    _write_json(b / ".zmetadata", zmeta)
    with pytest.raises(RuntimeError, match="Inconsistent"):
        m.import_verified_r1b_block(b, tiny[3])


def test_global_receipt_corruption_blocks_finalize(tiny):
    a = source_block(tiny, 0)
    b = source_block(tiny, 1)
    m.import_verified_r1b_block(a, tiny[3])
    st = m.import_verified_r1b_block(b, tiny[3])
    (st.staging_path / "streamflow/1.1").write_bytes(b"wrong")
    with pytest.raises(RuntimeError, match="altered"):
        m.finalize_full_retrospective(tiny[3])
    assert not st.output_path.exists()


def test_stale_lock_blocks_import(tiny):
    a = source_block(tiny, 0)
    parent = tiny[3]
    parent.mkdir()
    (parent / f".{m.GLOBAL_NAME}.lock").mkdir()
    with pytest.raises(RuntimeError, match="lock"):
        m.import_verified_r1b_block(a, parent)


def test_final_cannot_be_replaced(tiny):
    first = source_block(tiny, 0)
    second = source_block(tiny, 1)
    m.import_verified_r1b_block(first, tiny[3])
    m.import_verified_r1b_block(second, tiny[3])
    m.finalize_full_retrospective(tiny[3])
    with pytest.raises(RuntimeError, match="already exists"):
        m.import_verified_r1b_block(first, tiny[3])


def test_manifest_uses_no_local_path(tiny):
    first = source_block(tiny, 0)
    st = m.import_verified_r1b_block(first, tiny[3])
    receipt = (st.staging_path / "_block_receipts/0000.json").read_text()
    assert str(tiny[2]) not in receipt


def test_no_stray_files_in_final(tiny):
    first = source_block(tiny, 0)
    second = source_block(tiny, 1)
    m.import_verified_r1b_block(first, tiny[3])
    st = m.import_verified_r1b_block(second, tiny[3])
    # A stray completion receipt makes finalization fail closed.
    (st.staging_path / "_block_receipts/noise.json").write_text("{}")
    with pytest.raises(RuntimeError, match="incomplete"):
        m.finalize_full_retrospective(tiny[3])


def test_cannot_use_symbolic_stage(tiny):
    first = source_block(tiny, 0)
    final, stage, _ = m._locations(tiny[3])
    tiny[3].mkdir()
    stage.symlink_to(tiny[2], target_is_directory=True)
    with pytest.raises(RuntimeError, match="Real directory"):
        m.import_verified_r1b_block(first, tiny[3])


def test_complete_source_metadata_continuity(tiny):
    first = source_block(tiny, 0)
    last = source_block(tiny, 1)
    m.import_verified_r1b_block(first, tiny[3])
    st = m.import_verified_r1b_block(last, tiny[3])
    result = m.finalize_full_retrospective(tiny[3])
    data = json.loads((result.output_path / ".zmetadata").read_text())
    attrs = data["metadata"]["streamflow/.zattrs"]
    assert attrs["scale_factor"] == 0.009999999776482582
    assert attrs["missing_value"] == -999900


def test_false_published_directory_is_not_trusted(tiny):
    final, _, _ = m._locations(tiny[3])
    final.mkdir(parents=True)
    with pytest.raises(RuntimeError, match="Missing required object"):
        m.inspect_assembly(tiny[3])


def test_symlinked_global_chunk_directory_is_rejected(tiny):
    source = source_block(tiny, 0)
    status = m.import_verified_r1b_block(source, tiny[3])
    (status.staging_path / "_block_receipts/0000.json").unlink()
    # Directory could be replaced by a symlink; never write through it.
    (status.staging_path / "streamflow/0.0").unlink()
    (status.staging_path / "streamflow/0.1").unlink()
    (status.staging_path / "streamflow").rmdir()
    (status.staging_path / "streamflow").symlink_to(source / "streamflow", target_is_directory=True)
    with pytest.raises(RuntimeError, match="Real directory"):
        m.import_verified_r1b_block(source, tiny[3])


def test_read_only_status_after_import(tiny):
    source = source_block(tiny, 0)
    status = m.import_verified_r1b_block(source, tiny[3])
    before = sorted(str(p) for p in status.staging_path.rglob("*"))
    current = m.inspect_assembly(tiny[3])
    after = sorted(str(p) for p in status.staging_path.rglob("*"))
    assert current.completed_blocks == 1
    assert before == after


def test_corrupt_feature_ids_rejected_even_with_matching_receipts(tiny):
    source = source_block(tiny, 0)
    new_values = np.array([101, 179, 181, 183, 186], dtype="<i8").tobytes()
    (source / "feature_id/0").write_bytes(new_values)
    manifest = json.loads((source / "_source_manifest.json").read_text())
    rec = manifest["objects"]["feature_id/0"]
    rec["sha256"] = hashlib.sha256(new_values).hexdigest()
    _write_json(source / "_source_manifest.json", manifest)
    _write_json(source / "_receipts/feature_id_0.json", rec)
    with pytest.raises(RuntimeError, match="feature-ID sequence"):
        m.verify_r1b_block(source)


def test_changed_scale_factor_rejected(tiny):
    source = source_block(tiny, 0)
    meta = json.loads((source / ".zmetadata").read_text())
    meta["metadata"]["streamflow/.zattrs"]["scale_factor"] = 1.0
    _write_json(source / ".zmetadata", meta)
    with pytest.raises(RuntimeError, match="scientific encoding"):
        m.verify_r1b_block(source)


def test_resume_after_interrupted_final_metadata_publication(tiny):
    first = source_block(tiny, 0)
    second = source_block(tiny, 1)
    m.import_verified_r1b_block(first, tiny[3])
    st = m.import_verified_r1b_block(second, tiny[3])
    meta = json.loads((st.staging_path / "_planned_zmetadata.json").read_text())
    path = st.staging_path / "streamflow/.zarray"
    path.write_bytes(m._json_bytes(meta["metadata"]["streamflow/.zarray"]))
    result = m.finalize_full_retrospective(tiny[3])
    assert result.published


def test_empty_stage_lock_blocks_status(tiny):
    parent = tiny[3]
    parent.mkdir()
    (parent / f".{m.GLOBAL_NAME}.lock").mkdir()
    with pytest.raises(RuntimeError, match="lock"):
        m.inspect_assembly(parent)
