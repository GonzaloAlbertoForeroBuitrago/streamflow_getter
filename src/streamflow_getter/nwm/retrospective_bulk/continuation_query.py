"""Bounded local queries across the retrospective and published no-DA segments.

Opening the collection validates its metadata and coordinates. A query hashes
and decodes only the compressed flow chunks it needs, using the same verified
byte buffers for decoding. It neither downloads nor rewrites either archive,
and it does not claim that unselected flow chunks have been revalidated.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

from streamflow_getter.nwm_bulk_contract import decode_raw_streamflow

from . import materialize as _materialize
from .planner import parse_utc_hour

if TYPE_CHECKING:
    import xarray as xr

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_HOUR = timedelta(hours=1)
_FILL = -999900
_SCALE = np.float32(0.01)
_OFFSET = np.float32(0)


@dataclass
class _Reference:
    path: Path
    metadata: dict[str, Any]
    ids: np.ndarray
    layout: Any
    first_utc: datetime
    receipts: dict[int, dict[str, Any]] = field(default_factory=dict)

    @property
    def end_utc(self) -> datetime:
        return self.first_utc + self.layout.hours * _HOUR


def _boundary(value: str) -> datetime:
    stamp = parse_utc_hour(value)
    if len(value) == 10:
        raise ValueError("History query boundaries require explicit UTC hours")
    return stamp


def _requested_ids(values) -> np.ndarray:
    ids = np.asarray(values)
    if (
        ids.ndim != 1
        or not ids.size
        or ids.dtype.kind not in "iu"
        or ids.dtype.itemsize > 8
        or np.any(ids <= 0)
    ):
        raise ValueError("feature_ids must be a nonempty 1D array of positive integers")
    if ids.dtype.kind == "u" and int(ids.max()) > np.iinfo(np.int64).max:
        raise ValueError("feature_ids exceed signed int64 range")
    ids = ids.astype(np.int64, copy=True)
    if np.unique(ids).size != ids.size:
        raise ValueError("feature_ids must be unique")
    return ids


def _object_record(value) -> None:
    if (
        not isinstance(value, dict)
        or set(value) != {"bytes", "sha256"}
        or type(value.get("bytes")) is not int
        or not 0 < value["bytes"] <= _materialize._MAX_CHUNK_BYTES
        or not isinstance(value.get("sha256"), str)
        or not _SHA256.fullmatch(value["sha256"])
    ):
        raise RuntimeError("Invalid retrospective object receipt")


def _block_receipt(reference: _Reference, index: int) -> dict[str, Any]:
    if index in reference.receipts:
        return reference.receipts[index]
    layout = reference.layout
    _materialize._check_directory(reference.path / "_block_receipts")
    record, _ = _materialize._read_json(
        reference.path / "_block_receipts" / f"{index:04d}.json",
        limit=32 * 1024,
    )
    objects = record.get("objects")
    expected = {f"streamflow/{index}.{r}" for r in range(layout.reach_blocks)}
    expected |= {f"time/{index}", "feature_id/0"}
    if (
        type(record.get("time_chunk_index")) is not int
        or record["time_chunk_index"] != index
        or record.get("status") != "verified"
        or record.get("source_metadata_sha256") != layout.source_metadata_sha
        or not isinstance(record.get("source_manifest_sha256"), str)
        or not _SHA256.fullmatch(record["source_manifest_sha256"])
        or type(record.get("hours")) is not int
        or record["hours"] != layout.hours_in(index)
        or not isinstance(objects, dict)
        or set(objects) != expected
    ):
        raise RuntimeError("Retrospective block receipt identity/inventory mismatch")
    for value in objects.values():
        _object_record(value)
    reference.receipts[index] = record
    return record


def _checked_bytes(path: Path, record: dict[str, Any]) -> bytes:
    """Read once, bound by the receipt, and hash those exact returned bytes."""
    _object_record(record)
    _materialize._check_directory(path.parent)
    _materialize._check_regular_file(path)
    if path.stat().st_size != record["bytes"]:
        raise RuntimeError(f"Selected object size changed: {path}")
    with path.open("rb") as handle:
        contents = handle.read(record["bytes"] + 1)
    if (
        len(contents) != record["bytes"]
        or hashlib.sha256(contents).hexdigest() != record["sha256"]
    ):
        raise RuntimeError(f"Selected object SHA-256 mismatch: {path}")
    return contents


def _decode_chunk(contents: bytes, descriptor: dict[str, Any]) -> np.ndarray:
    from numcodecs import get_codec

    try:
        decoded = get_codec(descriptor["compressor"]).decode(contents)
        array = np.frombuffer(decoded, dtype=np.dtype(descriptor["dtype"]))
    except Exception as error:
        raise RuntimeError(
            "Selected chunk cannot be decoded with its verified codec"
        ) from error
    shape = tuple(descriptor["chunks"])
    if array.size != int(np.prod(shape)):
        raise RuntimeError("Selected chunk has the wrong decoded shape")
    return array.reshape(shape, order="C")


def _read_reference(store: str | Path) -> _Reference:
    path = Path(store).expanduser().absolute()
    status = _materialize.inspect_assembly(path.parent)
    if not status.published or status.output_path.absolute() != path:
        raise ValueError("Expected the complete original retrospective Zarr")
    consolidated, _ = _materialize._read_json(path / ".zmetadata")
    _materialize._validate_global_metadata(consolidated)
    metadata = consolidated["metadata"]
    layout = _materialize._NWM30
    reference = _Reference(
        path, metadata, np.empty(0, dtype=np.int64), layout, _materialize.FIRST_UTC
    )
    initial = _block_receipt(reference, 0)["objects"]["feature_id/0"]
    ids = _decode_chunk(
        _checked_bytes(path / "feature_id/0", initial),
        metadata["feature_id/.zarray"],
    )
    if (
        ids.shape != (layout.reaches,)
        or np.any(ids <= 0)
        or not np.all(ids[1:] > ids[:-1])
        or hashlib.sha256(ids.astype("<i8", copy=False).tobytes()).hexdigest()
        != layout.feature_id_sha
    ):
        raise RuntimeError(
            "Retrospective feature IDs differ from the audited reference"
        )
    reference.ids = ids
    for index in range(layout.time_blocks):
        objects = _block_receipt(reference, index)["objects"]
        if objects["feature_id/0"] != initial:
            raise RuntimeError("Retrospective feature receipt changes between blocks")
        key = f"time/{index}"
        times = _decode_chunk(
            _checked_bytes(path / key, objects[key]), metadata["time/.zarray"]
        )
        first = index * layout.time_chunk
        logical = layout.hours_in(index)
        if not np.array_equal(times[:logical], np.arange(first, first + logical)):
            raise RuntimeError(
                "Retrospective hourly coordinates have gaps or duplicates"
            )
    return reference


def read_reference_feature_ids(store: str | Path) -> np.ndarray:
    """Read verified reference IDs and coordinates, without reading any flow.

    Completion metadata, coordinate bytes/hashes and all logical hourly
    coordinates are checked. Flow receipts are checked structurally, but no
    flow file is opened or hashed. This is not a full-archive integrity scan.
    """
    return _read_reference(store).ids.copy()


def _continuations(paths, reference_ids):
    if isinstance(paths, (str, Path)):
        raise TypeError("continuation_stores must be a collection of store paths")
    paths = tuple(paths)
    if not paths:
        return []
    from .continuation_store import inspect_no_da_segment

    receipts = [
        inspect_no_da_segment(path, reference_ids, verify_chunks=False)
        for path in paths
    ]
    receipts.sort(key=lambda item: item.start_utc)
    return receipts


def _pieces(reference: _Reference, receipts, first: datetime, end: datetime):
    """Require a contiguous collection; never resolve overlaps by priority."""
    cursor = reference.end_utc
    for receipt in receipts:
        if receipt.start_utc < cursor:
            raise ValueError("Historical stores overlap or duplicate an hour")
        if receipt.start_utc > cursor:
            raise ValueError("Historical stores have a gap between segments")
        if receipt.end_exclusive_utc <= receipt.start_utc:
            raise ValueError("Continuation segment has an empty time interval")
        cursor = receipt.end_exclusive_utc
    if first < reference.first_utc or end > cursor:
        raise ValueError("Requested time range is outside the available history")
    segments = [(reference.first_utc, reference.end_utc, None)] + [
        (item.start_utc, item.end_exclusive_utc, item) for item in receipts
    ]
    return [
        (max(a, first), min(b, end), a, receipt)
        for a, b, receipt in segments
        if a < end and b > first
    ]


def _selected_values(reference, receipt, begin, end, feature_positions):
    """Return packed values after selecting intersecting time/reach chunks."""
    if receipt is None:
        descriptor = reference.metadata["streamflow/.zarray"]

        def compressed(key, time_index):
            row = _block_receipt(reference, time_index)["objects"][key]
            return _checked_bytes(reference.path / key, row)
    else:
        from .continuation_store import verify_no_da_chunk

        descriptor = {
            "chunks": receipt.target_chunks,
            "dtype": "<i4",
            "compressor": {"id": "zstd", "level": 9},
        }

        def compressed(key, time_index):
            return verify_no_da_chunk(receipt, key)

    time_chunk, reach_chunk = descriptor["chunks"]
    result = np.empty((end - begin, len(feature_positions)), dtype=np.int32)
    groups = feature_positions // reach_chunk
    for time_index in range(begin // time_chunk, (end - 1) // time_chunk + 1):
        origin = time_index * time_chunk
        left, right = max(begin, origin), min(end, origin + time_chunk)
        for reach_index in np.unique(groups):
            columns = np.flatnonzero(groups == reach_index)
            local_columns = feature_positions[columns] - reach_index * reach_chunk
            key = f"streamflow/{time_index}.{int(reach_index)}"
            chunk = _decode_chunk(compressed(key, time_index), descriptor)
            result[left - begin : right - begin, columns] = chunk[
                left - origin : right - origin, local_columns
            ]
    return result


def _datetime64(value: datetime | str) -> np.datetime64:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if value.tzinfo is None or value.utcoffset() != timedelta(0):
            raise ValueError("Source reference time must explicitly use UTC")
    return np.datetime64(value.replace(tzinfo=None), "ns")


def _read_pieces(reference, pieces, positions, hours):
    """Combine the bounded selection while retaining each hour's provenance."""
    packed = np.empty((hours, len(positions)), dtype=np.int32)
    kinds, products, versions, scheduled = [], [], [], []
    reference_times = np.full(hours, np.datetime64("NaT", "ns"), dtype="datetime64[ns]")
    filled = 0
    for left, right, origin, receipt in pieces:
        count = (right - left) // _HOUR
        begin, stop = (left - origin) // _HOUR, (right - origin) // _HOUR
        packed[filled : filled + count] = _selected_values(
            reference, receipt, begin, stop, positions
        )
        if receipt is None:
            kinds.extend(["retrospective"] * count)
            products.extend(["retrospective"] * count)
            versions.extend(["3.0"] * count)
            scheduled.extend([""] * count)
        else:
            rows = receipt.sources[begin:stop]
            if len(rows) != count:
                raise RuntimeError(
                    "Continuation provenance does not cover selected hours"
                )
            for index, row in enumerate(rows):
                valid = left + index * _HOUR
                if _boundary(row.valid_time_utc) != valid:
                    raise RuntimeError(
                        "Continuation provenance is not in valid-time order"
                    )
                kinds.append("operational")
                products.append("analysis_assim_no_da")
                versions.append(row.reported_nwm_version)
                scheduled.append(row.scheduled_operational_version)
                reference_times[filled + index] = _datetime64(row.reference_time_utc)
        filled += count
    if filled != hours:
        raise RuntimeError("Historical query did not cover every requested hour")
    return packed, {
        "source_kind": ("time", kinds),
        "source_product": ("time", products),
        "nwm_version_literal": ("time", versions),
        "scheduled_operational_version": ("time", scheduled),
        "reference_time": ("time", reference_times),
    }


def read_nwm_history(
    retrospective_store: str | Path,
    continuation_stores=(),
    *,
    feature_ids,
    start: str,
    end_exclusive: str,
    raw: bool = False,
    max_values: int = 1_000_000,
) -> xr.Dataset:
    """Read a bounded, eager ``xarray.Dataset`` with time × feature_id flow.

    Times are whole UTC hours in ``[start, end_exclusive)``. Requested ID order
    is retained; absent IDs and uncovered/overlapping hours raise exceptions.
    ``max_values`` is checked before opening flow data. The result includes
    per-hour source kind, product, literal model version, scheduled version,
    and the source reference time (NaT for the retrospective).

    Only requested compressed flow chunks are rehashed and decoded. Coordinate
    validation is local; no network calls, writes, or full flow scan occur.
    A consistent axis does not imply homogeneous model physics or forcings.
    """
    import xarray as xr

    if type(raw) is not bool:
        raise TypeError("raw must be a bool")
    if type(max_values) is not int or max_values < 1:
        raise ValueError("max_values must be a positive integer")
    first, end = _boundary(start), _boundary(end_exclusive)
    if end <= first:
        raise ValueError("end_exclusive must be later than start")
    ids = _requested_ids(feature_ids)
    hours = (end - first) // _HOUR
    if hours * len(ids) > max_values:
        raise ValueError(
            "Requested history exceeds max_values; select fewer hours or IDs"
        )

    reference = _read_reference(retrospective_store)
    positions = np.searchsorted(reference.ids, ids)
    present = positions < reference.ids.size
    present[present] = reference.ids[positions[present]] == ids[present]
    if not np.all(present):
        raise KeyError(f"Unknown reference feature IDs: {ids[~present].tolist()}")
    receipts = _continuations(continuation_stores, reference.ids)
    pieces = _pieces(reference, receipts, first, end)
    packed, provenance = _read_pieces(reference, pieces, positions, hours)

    attrs = {"units": "m3 s-1", "long_name": "River Flow"}
    if raw:
        values = packed
        attrs.update(
            {
                "_FillValue": np.int32(_FILL),
                "missing_value": np.int32(_FILL),
                "scale_factor": _SCALE,
                "add_offset": _OFFSET,
                "representation": "native packed int32; apply CF scale and missing mask",
            }
        )
    else:
        values = decode_raw_streamflow(
            packed, fill_value=_FILL, scale_factor=_SCALE, add_offset=_OFFSET
        )
    times = _datetime64(first) + np.arange(hours) * np.timedelta64(1, "h")
    result = xr.Dataset(
        {"streamflow": (("time", "feature_id"), values, attrs)},
        coords={
            "time": times,
            "feature_id": ids,
            **provenance,
        },
        attrs={
            "time_zone": "UTC",
            "network_access": "none",
            "integrity_scope": "metadata, coordinates, and selected flow chunks",
            "full_archive_flow_scan": "not performed",
            "scientific_scope": "retrospective and operational products retain distinct provenance",
        },
    )
    result.time.attrs["timezone"] = "UTC"
    result.reference_time.attrs.update(
        {
            "timezone": "UTC",
            "long_name": "source physical reference time",
            "missing_value_meaning": "not applicable to retrospective simulation",
        }
    )
    result.scheduled_operational_version.attrs["empty_value_meaning"] = (
        "not applicable to retrospective simulation"
    )
    return result
