"""Small real Zstd chunks exercise the seam reader without remote access.

The retrospective is published through its existing assembler fixture. The
synthetic two-hour continuation uses the segment inspector's return contract;
the inspector and downloader have their own source/provenance tests.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from test_nwm_retrospective_continuation_example import (
    published_reference as published_reference,
)
from test_nwm_retrospective_r2b_materialize import tiny as tiny
from test_nwm_retrospective_continuation_store import (
    tiny_segment_inputs as tiny_segment_inputs,
    tiny_segment_store as tiny_segment_store,
)

from streamflow_getter.nwm.retrospective_bulk import continuation_query as q
from streamflow_getter.nwm.retrospective_bulk import materialize as m


def _stamp(value):
    return value.isoformat().replace("+00:00", "Z")


def _replace_object(store, index, key, contents):
    (store / key).write_bytes(contents)
    path = store / "_block_receipts" / f"{index:04d}.json"
    receipt = json.loads(path.read_bytes())
    receipt["objects"][key] = {
        "bytes": len(contents),
        "sha256": hashlib.sha256(contents).hexdigest(),
    }
    path.write_bytes(m._json_bytes(receipt))


@pytest.fixture
def reference(published_reference):
    _, status, ids, codec = published_reference
    store = status.output_path
    # The final logical hour is local row1. Its following rows are padding.
    first = np.array(
        [[11, 12, 13], [0, -999900, 203], [91, 92, 93], [94, 95, 96]], dtype="<i4"
    )
    last = np.array(
        [[14, 15, -999900], [204, 205, -999900], [97, 98, 99], [1, 2, 3]], dtype="<i4"
    )
    for key, array in (("streamflow/1.0", first), ("streamflow/1.1", last)):
        _replace_object(store, 1, key, codec.encode(array.tobytes()))
    return store, ids, codec


@pytest.fixture
def bridge(reference, tmp_path, monkeypatch):
    from streamflow_getter.nwm.retrospective_bulk import continuation_store as s

    _, ids, codec = reference
    path = tmp_path / "bridge.zarr"
    (path / "streamflow").mkdir(parents=True)
    begin = m.FIRST_UTC + timedelta(hours=m._NWM30.hours)
    arrays = (
        np.array(
            [[100, -999900, 303], [0, 402, 403], [91, 92, 93], [94, 95, 96]],
            dtype="<i4",
        ),
        np.array(
            [[304, 305, -999900], [404, 405, -999900], [97, 98, 99], [1, 2, 3]],
            dtype="<i4",
        ),
    )
    objects = {}
    for index, array in enumerate(arrays):
        contents = codec.encode(array.tobytes())
        key = f"streamflow/0.{index}"
        (path / key).write_bytes(contents)
        objects[key] = {
            "bytes": len(contents),
            "sha256": hashlib.sha256(contents).hexdigest(),
        }
    sources = tuple(
        SimpleNamespace(
            valid_time_utc=_stamp(begin + timedelta(hours=index)),
            nominal_cycle_utc=_stamp(begin + timedelta(hours=index)),
            reference_time_utc=_stamp(begin + timedelta(hours=index - 3)),
            reported_nwm_version="v2.2",
            scheduled_operational_version="2.1",
        )
        for index in range(2)
    )
    receipt = SimpleNamespace(
        path=path,
        start_utc=begin,
        end_exclusive_utc=begin + timedelta(hours=2),
        hours=2,
        target_chunks=(4, 3),
        sources=sources,
    )

    def inspect(candidate, reference_ids, *, verify_chunks=False):
        assert Path(candidate) == path
        np.testing.assert_array_equal(reference_ids, ids)
        assert verify_chunks is False
        return receipt

    def verified_chunk(current, key):
        assert current is receipt
        return q._checked_bytes(path / key, objects[key])

    monkeypatch.setattr(s, "inspect_no_da_segment", inspect)
    monkeypatch.setattr(s, "verify_no_da_chunk", verified_chunk)
    return receipt


def _read(reference, *, first=5, stop=6, ids=(101,), bridges=(), **kwargs):
    return q.read_nwm_history(
        reference[0],
        bridges,
        feature_ids=ids,
        start=_stamp(m.FIRST_UTC + timedelta(hours=first)),
        end_exclusive=_stamp(m.FIRST_UTC + timedelta(hours=stop)),
        **kwargs,
    )


def test_reference_reader_checks_only_coordinates(reference):
    store, expected_ids, _ = reference
    for chunk in (store / "streamflow").iterdir():
        chunk.write_bytes(b"poisoned flow must not be read")
    np.testing.assert_array_equal(q.read_reference_feature_ids(store), expected_ids)


def test_raw_result_preserves_requested_order_zero_and_fill(reference):
    result = _read(reference, ids=(181, 101, 179, 185), raw=True)
    assert result.streamflow.dims == ("time", "feature_id")
    assert result.streamflow.dtype == np.dtype("int32")
    assert result.feature_id.values.tolist() == [181, 101, 179, 185]
    np.testing.assert_array_equal(result.streamflow.values, [[203, 0, -999900, 205]])
    assert result.streamflow.attrs["scale_factor"].dtype == np.dtype("float32")


def test_decoded_result_applies_source_float32_scale_and_masks_fill(reference):
    result = _read(reference, ids=(181, 101, 179))
    values = result.streamflow.values
    assert values[0, 0] == np.float64(203) * np.float64(np.float32(0.01))
    assert values[0, 1] == 0
    assert np.isnan(values[0, 2])
    assert result.streamflow.attrs["units"] == "m3 s-1"
    assert "scale_factor" not in result.streamflow.attrs


def test_seam_uses_separate_local_rows_and_per_hour_provenance(reference, bridge):
    result = _read(
        reference, stop=8, ids=(181, 101, 179, 185), bridges=(bridge.path,), raw=True
    )
    np.testing.assert_array_equal(
        result.streamflow.values,
        [
            [203, 0, -999900, 205],
            [303, 100, -999900, 305],
            [403, 0, 402, 405],
        ],
    )
    assert np.all(np.diff(result.time.values) == np.timedelta64(1, "h"))
    assert result.source_kind.values.tolist() == [
        "retrospective",
        "operational",
        "operational",
    ]
    assert result.source_product.values.tolist() == [
        "retrospective",
        "analysis_assim_no_da",
        "analysis_assim_no_da",
    ]
    assert result.nwm_version_literal.values.tolist() == ["3.0", "v2.2", "v2.2"]
    assert result.scheduled_operational_version.values.tolist() == ["", "2.1", "2.1"]
    assert np.isnat(result.reference_time.values[0])
    np.testing.assert_array_equal(
        result.time.values[1:] - result.reference_time.values[1:],
        [np.timedelta64(3, "h"), np.timedelta64(3, "h")],
    )


def test_only_selected_retrospective_flow_chunk_is_opened(reference, monkeypatch):
    store, _, _ = reference
    for chunk in (store / "streamflow").iterdir():
        if chunk.name != "1.0":
            chunk.write_bytes(b"poisoned unselected chunk")
    original = q._checked_bytes
    flow_reads = []

    def guarded(path, record):
        if path.parent.name == "streamflow":
            flow_reads.append(path.name)
        return original(path, record)

    monkeypatch.setattr(q, "_checked_bytes", guarded)
    result = _read(reference, raw=True)
    assert result.streamflow.values.tolist() == [[0]]
    assert flow_reads == ["1.0"]


def test_only_selected_bridge_chunk_is_opened(reference, bridge):
    (bridge.path / "streamflow/0.1").write_bytes(b"poisoned unselected bridge chunk")
    result = _read(reference, first=6, stop=8, bridges=(bridge.path,), raw=True)
    assert result.streamflow.values.tolist() == [[100], [0]]


@pytest.mark.parametrize("action", ["missing", "same_length_corruption"])
def test_selected_chunk_failure_cannot_appear_as_missing_values(reference, action):
    path = reference[0] / "streamflow/1.0"
    if action == "missing":
        path.unlink()
    else:
        original = path.read_bytes()
        path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    with pytest.raises(RuntimeError, match="Missing required object|SHA-256"):
        _read(reference)


def test_coordinate_gap_is_rejected_even_with_updated_object_hash(reference):
    store, _, codec = reference
    contents = codec.encode(np.array([4, 6, 0, 0], dtype="<i8").tobytes())
    _replace_object(store, 1, "time/1", contents)
    with pytest.raises(RuntimeError, match="coordinates have gaps"):
        _read(reference)


def test_short_decoded_flow_chunk_is_not_padded_with_uninitialized_values(reference):
    store, _, codec = reference
    contents = codec.encode(np.array([1, 2], dtype="<i4").tobytes())
    _replace_object(store, 1, "streamflow/1.0", contents)
    with pytest.raises(RuntimeError, match="wrong decoded shape"):
        _read(reference, raw=True)


def test_wrong_reference_feature_order_is_rejected(reference):
    store, ids, codec = reference
    altered = ids.copy()
    altered[:2] = altered[1::-1]
    contents = codec.encode(altered.astype("<i8").tobytes())
    _replace_object(store, 0, "feature_id/0", contents)
    with pytest.raises(RuntimeError, match="feature IDs differ"):
        _read(reference)


@pytest.mark.parametrize("hours, message", [(1, "gap"), (-1, "overlap")])
def test_collection_rejects_gap_or_overlap_before_flow_reads(
    reference, bridge, monkeypatch, hours, message
):
    bridge.start_utc += timedelta(hours=hours)
    bridge.end_exclusive_utc += timedelta(hours=hours)

    def forbidden(*args, **kwargs):
        pytest.fail("Flow must not be read from an invalid collection")

    monkeypatch.setattr(q, "_selected_values", forbidden)
    with pytest.raises(ValueError, match=message):
        _read(reference, stop=8, bridges=(bridge.path,))


def test_duplicate_store_rejected(reference, bridge):
    with pytest.raises(ValueError, match="overlap|duplicate"):
        _read(reference, stop=8, bridges=(bridge.path, bridge.path))


def test_out_of_coverage_is_not_silently_padded(reference):
    with pytest.raises(ValueError, match="outside the available history"):
        _read(reference, stop=7)


def test_unknown_reach_rejected_before_flow_reads(reference, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unknown IDs must fail before reading flow")

    monkeypatch.setattr(q, "_selected_values", forbidden)
    with pytest.raises(KeyError, match="Unknown reference feature"):
        _read(reference, ids=(999999,))


def test_value_limit_checked_before_opening_any_store(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Oversized query must fail before opening a store")

    monkeypatch.setattr(q, "_read_reference", forbidden)
    with pytest.raises(ValueError, match="max_values"):
        q.read_nwm_history(
            "absent",
            feature_ids=[101, 179],
            start="2023-02-01T00:00:00Z",
            end_exclusive="2023-02-02T00:00:00Z",
            max_values=47,
        )


@pytest.mark.parametrize(
    "ids",
    [
        [],
        [0],
        [-1],
        [101, 101],
        [True],
        [101.0],
        [[101]],
        np.array([2**63], dtype=np.uint64),
    ],
)
def test_invalid_requested_ids_fail_before_store_access(ids):
    with pytest.raises(ValueError, match="feature_ids"):
        q.read_nwm_history(
            "absent",
            feature_ids=ids,
            start="2023-02-01T00:00:00Z",
            end_exclusive="2023-02-01T01:00:00Z",
        )


@pytest.mark.parametrize(
    "start",
    [
        "2023-02-01",
        "2023-02-01T00:00:00",
        "2023-02-01T00:30:00Z",
        "2023-02-01T01:00:00+01:00",
    ],
)
def test_explicit_whole_utc_hours_required(start):
    with pytest.raises(ValueError):
        q.read_nwm_history(
            "absent",
            feature_ids=[101],
            start=start,
            end_exclusive="2023-02-02T00:00:00Z",
        )


def test_query_does_not_mutate_published_inputs(reference, bridge):
    roots = (reference[0], bridge.path)
    before = {
        str(path): path.read_bytes()
        for root in roots
        for path in root.rglob("*")
        if path.is_file()
    }
    _read(reference, stop=8, bridges=(bridge.path,))
    after = {
        str(path): path.read_bytes()
        for root in roots
        for path in root.rglob("*")
        if path.is_file()
    }
    assert after == before


def test_reference_refuses_partial_store(reference):
    store = reference[0]
    stage = store.with_name("." + store.name + ".partial")
    store.rename(stage)
    with pytest.raises(ValueError, match="complete original retrospective"):
        q.read_reference_feature_ids(store)


def _full_time_tiny_reference(segment_fixture, monkeypatch):
    """Construct all 574 tiny national blocks at the genuine 2023 seam.

    This synthetic published layout has only five reaches, but real compressed
    coordinate/flow chunks and the original hourly range. No national data are
    fetched or copied into a test fixture.
    """
    from numcodecs import Zstd

    ids = segment_fixture.reference_ids
    layout = replace(
        m._NWM30,
        reaches=len(ids),
        reach_chunk=3,
        feature_id_sha=hashlib.sha256(ids.tobytes()).hexdigest(),
        source_metadata_sha="a" * 64,
        source_root="fake/test/chrtout.zarr",
    )
    monkeypatch.setattr(m, "_NWM30", layout)
    store = segment_fixture.root / "retrospective" / m.GLOBAL_NAME
    store.mkdir(parents=True)
    consolidated = json.loads((segment_fixture.path / ".zmetadata").read_bytes())
    metadata = consolidated["metadata"]
    metadata[".zattrs"] = {}
    metadata["streamflow/.zarray"]["shape"] = [layout.hours, layout.reaches]
    metadata["time/.zarray"]["shape"] = [layout.hours]
    for key, value in metadata.items():
        target = store / key
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(m._json_bytes(value))
    (store / ".zmetadata").write_bytes(m._json_bytes(consolidated))
    (store / "_block_receipts").mkdir()
    codec = Zstd(level=9)

    def write(key, values):
        contents = codec.encode(values.tobytes())
        (store / key).write_bytes(contents)
        return {"bytes": len(contents), "sha256": hashlib.sha256(contents).hexdigest()}

    feature_receipt = write("feature_id/0", ids.astype("<i8"))
    for index in range(layout.time_blocks):
        logical = layout.hours_in(index)
        times = np.arange(
            index * layout.time_chunk, (index + 1) * layout.time_chunk, dtype="<i8"
        )
        objects = {
            "feature_id/0": feature_receipt,
            f"time/{index}": write(f"time/{index}", times),
        }
        for reach_index in range(layout.reach_blocks):
            first = reach_index * layout.reach_chunk
            width = min(layout.reach_chunk, layout.reaches - first)
            values = np.full(
                (layout.time_chunk, layout.reach_chunk), -999900, dtype="<i4"
            )
            values[:logical, :width] = 0
            if index == layout.time_blocks - 1:
                values[logical - 1, :width] = np.arange(
                    200 + first, 200 + first + width
                )
            key = f"streamflow/{index}.{reach_index}"
            objects[key] = write(key, values)
        receipt = {
            "time_chunk_index": index,
            "status": "verified",
            "source_metadata_sha256": layout.source_metadata_sha,
            "source_manifest_sha256": "b" * 64,
            "hours": logical,
            "objects": objects,
        }
        (store / "_block_receipts" / f"{index:04d}.json").write_bytes(
            m._json_bytes(receipt)
        )
    (store / "_complete_manifest.json").write_bytes(
        m._json_bytes(
            {
                "status": "complete",
                "source_root": f"s3://{layout.source_root}",
                "source_metadata_sha256": layout.source_metadata_sha,
                "ordered_feature_id_sha256": layout.feature_id_sha,
                "shape": [layout.hours, layout.reaches],
                "time_chunks": layout.time_blocks,
                "reach_chunks": layout.reach_blocks,
                "nwm_version": "3.0",
                "variable": "streamflow",
                "zmetadata_sha256": hashlib.sha256(
                    m._json_bytes(consolidated)
                ).hexdigest(),
            }
        )
    )
    return store


def test_actual_segment_inspector_and_reader_join_the_genuine_2023_seam(
    tiny_segment_store,
    monkeypatch,
):
    fixture = tiny_segment_store
    store = _full_time_tiny_reference(fixture, monkeypatch)
    # This integration calls the real segment inspector and selected-chunk
    # verifier; only its staging fixture replaces HTTP with local bytes.
    result = q.read_nwm_history(
        store,
        (fixture.path,),
        feature_ids=[185, 101],
        start="2023-02-01T00:00:00Z",
        end_exclusive="2023-02-01T03:00:00Z",
        raw=True,
    )
    np.testing.assert_array_equal(
        result.streamflow.values,
        np.vstack(
            (
                [204, 200],
                fixture.expected_raw[:, [4, 0]],
            )
        ),
    )
    assert result.time.values.astype("datetime64[h]").tolist() == [
        np.datetime64("2023-02-01T00", "h").astype(object),
        np.datetime64("2023-02-01T01", "h").astype(object),
        np.datetime64("2023-02-01T02", "h").astype(object),
    ]
    assert result.nwm_version_literal.values.tolist() == ["3.0", "v2.2", "v2.2"]
    assert result.scheduled_operational_version.values.tolist() == ["", "2.1", "2.1"]
    assert result.reference_time.values[1] == np.datetime64("2023-01-31T22:00:00")

    # An unselected retrospective time chunk is not read by the query.
    (store / "streamflow/0.0").write_bytes(b"poisoned unselected flow")
    q.read_nwm_history(
        store,
        (fixture.path,),
        feature_ids=[101],
        start="2023-02-01T00:00:00Z",
        end_exclusive="2023-02-01T03:00:00Z",
    )
    # A selected continuation chunk must fail its real object integrity check.
    (fixture.path / "streamflow/0.0").write_bytes(b"poisoned selected flow")
    with pytest.raises(ValueError, match="object size mismatch|SHA-256"):
        q.read_nwm_history(
            store,
            (fixture.path,),
            feature_ids=[101],
            start="2023-02-01T00:00:00Z",
            end_exclusive="2023-02-01T03:00:00Z",
        )
