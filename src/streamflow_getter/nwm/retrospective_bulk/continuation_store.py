"""Publish one bounded, independently verified no-DA continuation Zarr.

The pilot accepts at most 24 hourly national sources. It never opens the
retrospective for writing. A disk-backed logical matrix feeds one padded
672-by-30,000 chunk at a time; row zero is the first operational valid hour.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from itertools import islice
from pathlib import Path

import numpy as np

from streamflow_getter.nwm_bulk import _sha256_file
from streamflow_getter.nwm_bulk_contract import inspect_native_channel_dataset

from .continuation_audit import (
    _feature_ids,
    plan_feature_alignment,
    project_raw_streamflow,
)
from .continuation_plan import (
    NoDAContinuationSegment,
    iter_no_da_sources,
    plan_no_da_continuation,
)
from .materialize import GLOBAL_NAME
from .planner import (
    FIRST_UTC,
    HOURS_PER_BLOCK,
    ORDERED_FEATURE_ID_SHA256,
    REACHES_PER_CHUNK,
    SOURCE_REACHES,
)

_MANIFEST = "_no_da_segment_manifest.json"
_KIND = "nwm_no_da_continuation_segment"
_MAX_HOURS = 24
_MAX_MANIFEST_BYTES = 2 << 20
_DEFAULT_MIN_FREE_BYTES = 1 << 30
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_GENERATION = re.compile(r"[1-9][0-9]*\Z")
_FLOW_KEY = re.compile(r"streamflow/0\.[0-9]+\Z")
_HOUR = timedelta(hours=1)
_FILL = -999900
_ENCODING = {
    "raw_dtype": "int32",
    "units": "m3 s-1",
    "missing_value": _FILL,
    "scale_dtype": "float32",
    "scale_bits_hex": "0ad7233c",
    "offset_dtype": "float32",
    "offset_bits_hex": "00000000",
}


@dataclass(frozen=True)
class NoDAStoredObject:
    path: str
    bytes: int
    sha256: str


@dataclass(frozen=True)
class NoDAStoredSource:
    valid_time_utc: str
    nominal_cycle_utc: str
    reference_time_utc: str
    reference_to_valid_minutes: int
    native_url: str
    generation: str
    etag: str
    sha256: str
    size_bytes: int
    scheduled_operational_version: str
    reported_nwm_version: str
    reported_code_version: str | None
    version_discrepancy: bool | None
    reported_model_initialization_time: str | None
    source_ordered_feature_id_sha256: str
    source_feature_count: int
    extra_source_ids: tuple[int, ...]


@dataclass(frozen=True)
class NoDASegmentReceipt:
    path: Path
    manifest_path: Path
    disposition: str
    start_utc: datetime
    end_exclusive_utc: datetime
    hours: int
    feature_count: int
    global_block_index: int
    offset_in_global_block: int
    target_chunks: tuple[int, int]
    ordered_feature_id_sha256: str
    manifest_sha256: str
    objects: tuple[NoDAStoredObject, ...]
    sources: tuple[NoDAStoredSource, ...]


def _json_bytes(value) -> bytes:
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode()


def _utc(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _segment_record(segment) -> dict:
    record = asdict(segment)
    record["start_utc"] = _utc(segment.start_utc)
    record["end_exclusive_utc"] = _utc(segment.end_exclusive_utc)
    return json.loads(_json_bytes(record))


def _validated_segment(segment):
    if not isinstance(segment, NoDAContinuationSegment):
        raise TypeError("segment must be a NoDAContinuationSegment")
    if (
        type(segment.logical_hours) is not int
        or not 1 <= segment.logical_hours <= _MAX_HOURS
    ):
        raise ValueError("The continuation pilot requires one segment of 1..24 hours")
    sources = tuple(iter_no_da_sources(segment))
    if segment.target_shape != (
        segment.logical_hours,
        SOURCE_REACHES,
    ) or segment.target_chunks != (HOURS_PER_BLOCK, REACHES_PER_CHUNK):
        raise ValueError("Segment differs from the canonical national target layout")
    return sources


def _reference_ids(reference_feature_ids) -> np.ndarray:
    ids = _feature_ids(reference_feature_ids, "reference_feature_ids")
    if (
        ids.shape != (SOURCE_REACHES,)
        or hashlib.sha256(ids.tobytes()).hexdigest() != ORDERED_FEATURE_ID_SHA256
    ):
        raise ValueError(
            "Reference IDs differ from the canonical retrospective network"
        )
    ids.setflags(write=False)
    return ids


def _zstd_bound(size: int) -> int:
    # ZSTD_COMPRESSBOUND: all sizes here are far below ZSTD_MAX_INPUT_SIZE.
    return (
        size + (size >> 8) + (((128 << 10) - size) >> 11 if size < (128 << 10) else 0)
    )


def required_segment_disk_bytes(
    segment: NoDAContinuationSegment, *, min_free_bytes: int = 0
) -> int:
    """Conservative peak disk reservation, not a predicted compressed size.

    Includes the logical raw memmap, compressBound for every padded physical
    data/coordinate chunk, metadata headroom and the requested free reserve.
    """
    _validated_segment(segment)
    if type(min_free_bytes) is not int or min_free_bytes < 0:
        raise ValueError("min_free_bytes must be a nonnegative integer")
    reach_chunks = (SOURCE_REACHES + REACHES_PER_CHUNK - 1) // REACHES_PER_CHUNK
    encoded_bound = reach_chunks * _zstd_bound(HOURS_PER_BLOCK * REACHES_PER_CHUNK * 4)
    encoded_bound += _zstd_bound(HOURS_PER_BLOCK * 8) + _zstd_bound(SOURCE_REACHES * 8)
    return (
        segment.logical_hours * SOURCE_REACHES * 4
        + encoded_bound
        + (4 << 20)
        + min_free_bytes
    )


def _descriptor(shape, chunks, dtype, fill=None) -> dict:
    return {
        "zarr_format": 2,
        "shape": list(shape),
        "chunks": list(chunks),
        "dtype": dtype,
        "compressor": {"id": "zstd", "level": 9},
        "fill_value": fill,
        "filters": None,
        "order": "C",
        "dimension_separator": ".",
    }


def _metadata(segment) -> dict:
    metadata = {
        ".zgroup": {"zarr_format": 2},
        ".zattrs": {
            "source_product": "analysis_assim_no_da",
            "source_selection": "tm00_per_nominal_cycle",
            "data_regime": "operational_no_da",
            "retrospective_archive_modified": False,
            "first_valid_time_utc": _utc(segment.start_utc),
            "end_exclusive_utc": _utc(segment.end_exclusive_utc),
        },
        "streamflow/.zarray": _descriptor(
            segment.target_shape, segment.target_chunks, "<i4", _FILL
        ),
        "streamflow/.zattrs": {
            "_ARRAY_DIMENSIONS": ["time", "feature_id"],
            "units": "m3 s-1",
            "missing_value": _FILL,
            "scale_factor": 0.009999999776482582,
            "add_offset": 0.0,
        },
        "time/.zarray": _descriptor(
            (segment.logical_hours,), (HOURS_PER_BLOCK,), "<i8"
        ),
        "time/.zattrs": {
            "_ARRAY_DIMENSIONS": ["time"],
            "units": "hours since 1979-02-01T01:00:00",
            "calendar": "proleptic_gregorian",
            "standard_name": "time",
        },
        "feature_id/.zarray": _descriptor((SOURCE_REACHES,), (SOURCE_REACHES,), "<i8"),
        "feature_id/.zattrs": {"_ARRAY_DIMENSIONS": ["feature_id"]},
    }
    return metadata


def _expected_keys(segment) -> set[str]:
    count = (SOURCE_REACHES + REACHES_PER_CHUNK - 1) // REACHES_PER_CHUNK
    return (
        set(_metadata(segment))
        | {".zmetadata", "time/0", "feature_id/0"}
        | {f"streamflow/0.{i}" for i in range(count)}
    )


def _regular(path: Path) -> None:
    if path.is_symlink() or not path.is_file() or path.parent.is_symlink():
        raise ValueError(f"Expected regular non-symlink file: {path}")


def _read_json(path: Path, limit=_MAX_MANIFEST_BYTES):
    _regular(path)
    if not 0 < path.stat().st_size <= limit:
        raise ValueError("Continuation manifest/metadata exceeds its size bound")
    blob = path.read_bytes()
    result = json.loads(blob)
    if not isinstance(result, dict):
        raise ValueError("Continuation JSON must contain an object")
    return result, blob


def _read_object(path: Path, record: NoDAStoredObject) -> bytes:
    file = path / record.path
    _regular(file)
    if file.stat().st_size != record.bytes:
        raise ValueError(f"Continuation object size mismatch: {record.path}")
    blob = file.read_bytes()
    if hashlib.sha256(blob).hexdigest() != record.sha256:
        raise ValueError(f"Continuation object SHA-256 mismatch: {record.path}")
    return blob


def _object_limit(key: str) -> int:
    if _FLOW_KEY.fullmatch(key):
        return _zstd_bound(HOURS_PER_BLOCK * REACHES_PER_CHUNK * 4)
    if key == "time/0":
        return _zstd_bound(HOURS_PER_BLOCK * 8)
    if key == "feature_id/0":
        return _zstd_bound(SOURCE_REACHES * 8)
    return 64 << 10


def _objects(record, segment) -> tuple[NoDAStoredObject, ...]:
    if not isinstance(record, dict) or set(record) != _expected_keys(segment):
        raise ValueError("Continuation object inventory is incomplete or unexpected")
    result = []
    for key, value in sorted(record.items()):
        if (
            not isinstance(value, dict)
            or set(value) != {"bytes", "sha256"}
            or type(value["bytes"]) is not int
            or not 0 < value["bytes"] <= _object_limit(key)
            or not isinstance(value["sha256"], str)
            or not _HASH.fullmatch(value["sha256"])
        ):
            raise ValueError("Invalid continuation object receipt")
        result.append(NoDAStoredObject(key, value["bytes"], value["sha256"]))
    return tuple(result)


def _provenance(staged) -> NoDAStoredSource:
    audit = staged.audit
    return NoDAStoredSource(
        valid_time_utc=audit.valid_time_utc,
        nominal_cycle_utc=audit.nominal_cycle_utc,
        reference_time_utc=audit.reference_time_utc,
        reference_to_valid_minutes=audit.reference_to_valid_minutes,
        native_url=audit.expected_source_url,
        generation=staged.receipt.generation,
        etag=staged.receipt.etag,
        sha256=staged.receipt.sha256,
        size_bytes=staged.receipt.size_bytes,
        scheduled_operational_version=audit.scheduled_operational_version,
        reported_nwm_version=audit.reported_nwm_version,
        reported_code_version=audit.reported_code_version,
        version_discrepancy=audit.version_discrepancy,
        reported_model_initialization_time=audit.reported_model_initialization_time,
        source_ordered_feature_id_sha256=audit.feature_alignment.source_ordered_sha256,
        source_feature_count=audit.feature_alignment.source_feature_count,
        extra_source_ids=audit.feature_alignment.extra_source_ids,
    )


def _validated_sources(segment, staged_sources, ids):
    from .continuation_sources import NoDAStagedSource, verify_staged_no_da_source

    expected = _validated_segment(segment)
    staged = tuple(islice(iter(staged_sources), segment.logical_hours + 1))
    if len(staged) != segment.logical_hours:
        raise ValueError(
            "Exactly one ordered staged source is required per segment hour"
        )
    checked = []
    for supplied, hour in zip(staged, expected, strict=True):
        if not isinstance(supplied, NoDAStagedSource) or supplied.config != hour.config:
            raise ValueError(
                "Staged source cycle/product does not match the planned hour"
            )
        actual = verify_staged_no_da_source(supplied, ids)
        if not actual.audit.coverage_ready_for_projection:
            raise ValueError("Staged source encoding or network cannot be projected")
        checked.append(actual)
    return tuple(checked)


def _parse_source(row, expected, ids) -> NoDAStoredSource:
    if not isinstance(row, dict) or set(row) != set(
        NoDAStoredSource.__dataclass_fields__
    ):
        raise ValueError("Invalid per-hour continuation source provenance")
    values = dict(row)
    extras = values["extra_source_ids"]
    if not isinstance(extras, list) or any(
        type(x) is not int or not 0 < x <= np.iinfo(np.int64).max for x in extras
    ):
        raise ValueError("Invalid extra source IDs in continuation provenance")
    extra_values = np.asarray(extras, dtype="<i8")
    positions = np.searchsorted(ids, extra_values)
    present = positions < ids.size
    if len(set(extras)) != len(extras) or np.any(
        ids[positions[present]] == extra_values[present]
    ):
        raise ValueError("Extra source IDs duplicate or overlap the reference network")
    values["extra_source_ids"] = tuple(extras)
    result = NoDAStoredSource(**values)
    _validate_source_identity(result, expected)
    if type(
        result.source_feature_count
    ) is not int or result.source_feature_count != len(ids) + len(extras):
        raise ValueError(
            "Continuation source feature count or coverage is inconsistent"
        )
    return result


def _validate_source_identity(source, expected) -> None:
    stamp = _utc(expected.valid_time_utc)
    if (
        source.valid_time_utc != stamp
        or source.nominal_cycle_utc != stamp
        or source.native_url != expected.native_url
        or source.scheduled_operational_version != expected.expected_operational_version
        or not isinstance(source.generation, str)
        or not _GENERATION.fullmatch(source.generation)
        or not isinstance(source.etag, str)
        or not source.etag
        or type(source.size_bytes) is not int
        or source.size_bytes <= 0
    ):
        raise ValueError("Continuation source identity disagrees with its planned hour")
    for value in (source.sha256, source.source_ordered_feature_id_sha256):
        if not isinstance(value, str) or not _HASH.fullmatch(value):
            raise ValueError("Invalid source SHA-256 in continuation provenance")
    _validate_source_science(source, expected.valid_time_utc)


def _validate_source_science(source, valid: datetime) -> None:
    if (
        not isinstance(source.reported_nwm_version, str)
        or not source.reported_nwm_version.strip()
    ):
        raise ValueError("Missing literal source model version")
    for value in (
        source.reported_code_version,
        source.reported_model_initialization_time,
    ):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError("Invalid literal model metadata")
    if (
        source.version_discrepancy is not None
        and type(source.version_discrepancy) is not bool
    ):
        raise ValueError("Invalid source version discrepancy flag")
    expected_discrepancy = (
        source.reported_nwm_version.removeprefix("v")
        != source.scheduled_operational_version
    )
    if source.version_discrepancy is not expected_discrepancy:
        raise ValueError("Literal source version disagrees with its discrepancy flag")
    if not isinstance(
        source.reference_time_utc, str
    ) or not source.reference_time_utc.endswith("Z"):
        raise ValueError("Source reference time must be explicit UTC")
    reference = datetime.fromisoformat(source.reference_time_utc.replace("Z", "+00:00"))
    minutes = (valid - reference).total_seconds() / 60
    if (
        type(source.reference_to_valid_minutes) is not int
        or source.reference_to_valid_minutes < 0
        or minutes != source.reference_to_valid_minutes
    ):
        raise ValueError(
            "Physical reference time disagrees with stored time difference"
        )


def _load_header(path, ids):
    record, blob = _read_json(path / _MANIFEST)
    if (
        type(record.get("schema")) is not int
        or record.get("schema") != 1
        or record.get("kind") != _KIND
        or record.get("status") != "complete"
        or record.get("source_product") != "analysis_assim_no_da"
        or record.get("transport_binding") != "gcs_generation_response_verified"
        or record.get("encoding") != _ENCODING
        or record.get("reference_network")
        != {
            "feature_count": SOURCE_REACHES,
            "ordered_feature_id_sha256": ORDERED_FEATURE_ID_SHA256,
        }
    ):
        raise ValueError(
            "Unexpected continuation completion manifest or scientific contract"
        )
    raw_segment = record.get("segment")
    if not isinstance(raw_segment, dict):
        raise ValueError("Continuation manifest lacks a segment")
    segment = plan_no_da_continuation(
        raw_segment.get("start_utc"),
        raw_segment.get("end_exclusive_utc"),
        max_segments=1,
    ).segments[0]
    expected = _validated_segment(segment)
    if _json_bytes(raw_segment) != _json_bytes(_segment_record(segment)):
        raise ValueError(
            "Continuation manifest segment differs from the canonical plan"
        )
    rows = record.get("sources")
    if not isinstance(rows, list) or len(rows) != segment.logical_hours:
        raise ValueError("Continuation source inventory is incomplete")
    sources = tuple(
        _parse_source(row, hour, ids) for row, hour in zip(rows, expected, strict=True)
    )
    return (
        segment,
        _objects(record.get("objects"), segment),
        sources,
        hashlib.sha256(blob).hexdigest(),
    )


def _verify_metadata(path, segment, objects) -> None:
    expected = _metadata(segment)
    expected[".zmetadata"] = {"zarr_consolidated_format": 1, "metadata": dict(expected)}
    lookup = {item.path: item for item in objects}
    for key, value in expected.items():
        if _json_bytes(json.loads(_read_object(path, lookup[key]))) != _json_bytes(
            value
        ):
            raise ValueError(f"Continuation Zarr metadata mismatch: {key}")


def _decode_coordinate(path, item, size):
    from numcodecs import Zstd

    raw = Zstd(level=9).decode(_read_object(path, item))
    if len(raw) != size * 8:
        raise ValueError("Continuation coordinate chunk has the wrong physical shape")
    return np.frombuffer(raw, dtype="<i8")


def inspect_no_da_segment(
    path: str | Path, reference_feature_ids, *, verify_chunks: bool = False
) -> NoDASegmentReceipt:
    """Validate completion, metadata and coordinates; optionally hash all flows.

    This local integrity check does not recontact source services. A reader may
    use ``verify_no_da_chunk`` to hash only the discharge chunks it requests.
    """
    if type(verify_chunks) is not bool:
        raise ValueError("verify_chunks must be boolean")
    local = Path(path).expanduser().absolute()
    if local.is_symlink() or not local.is_dir():
        raise ValueError("Continuation must be an existing non-symlink directory")
    ids = _reference_ids(reference_feature_ids)
    segment, objects, sources, digest = _load_header(local, ids)
    _verify_metadata(local, segment, objects)
    lookup = {item.path: item for item in objects}
    actual_ids = _decode_coordinate(local, lookup["feature_id/0"], SOURCE_REACHES)
    times = _decode_coordinate(local, lookup["time/0"], HOURS_PER_BLOCK)
    start_offset = (segment.start_utc - FIRST_UTC) // _HOUR
    if not np.array_equal(actual_ids, ids) or not np.array_equal(
        times[: segment.logical_hours],
        np.arange(start_offset, start_offset + segment.logical_hours, dtype="<i8"),
    ):
        raise ValueError(
            "Continuation coordinates differ from the planned network or hourly range"
        )
    if verify_chunks:
        for item in objects:
            if _FLOW_KEY.fullmatch(item.path):
                _read_object(local, item)
    return NoDASegmentReceipt(
        local,
        local / _MANIFEST,
        "verified_segment",
        segment.start_utc,
        segment.end_exclusive_utc,
        segment.logical_hours,
        SOURCE_REACHES,
        segment.global_block_index,
        segment.offset_in_global_block,
        segment.target_chunks,
        ORDERED_FEATURE_ID_SHA256,
        digest,
        objects,
        sources,
    )


def verify_no_da_chunk(receipt: NoDASegmentReceipt, key: str) -> bytes:
    """Return one compressed discharge chunk after size/hash verification."""
    if (
        not isinstance(receipt, NoDASegmentReceipt)
        or not isinstance(key, str)
        or not _FLOW_KEY.fullmatch(key)
    ):
        raise ValueError("Expected a verified segment receipt and streamflow chunk key")
    record, blob = _read_json(receipt.path / _MANIFEST)
    if hashlib.sha256(blob).hexdigest() != receipt.manifest_sha256:
        raise ValueError("Continuation completion manifest changed after inspection")
    item = next((item for item in receipt.objects if item.path == key), None)
    if item is None or record.get("objects", {}).get(key) != {
        "bytes": item.bytes,
        "sha256": item.sha256,
    }:
        raise ValueError("Selected chunk is absent from the verified inventory")
    return _read_object(receipt.path, item)


def _output_location(output_path) -> Path:
    output = Path(output_path).expanduser().absolute()
    for ancestor in (output, *output.parents):
        if ancestor.is_symlink():
            raise ValueError("Continuation destination must not traverse symlinks")
        if ancestor.name == GLOBAL_NAME or (
            ancestor != output and (ancestor / ".zgroup").exists()
        ):
            raise ValueError(
                "Continuation cannot be written into the retrospective or another Zarr"
            )
    if output == output.parent:
        raise ValueError("Invalid continuation output directory")
    return output


def _write_bytes(path, blob):
    with path.open("xb") as file:
        file.write(blob)
        file.flush()
        os.fsync(file.fileno())


def _fsync_directory(path):
    descriptor = os.open(path, os.O_RDONLY)
    try:
        try:
            os.fsync(descriptor)
        except OSError as error:
            if error.errno not in (errno.EINVAL, errno.ENOTSUP):
                raise
    finally:
        os.close(descriptor)


def _write_object(stage, key, blob, objects):
    path = stage / key
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_bytes(path, blob)
    objects[key] = {"bytes": len(blob), "sha256": hashlib.sha256(blob).hexdigest()}


def _read_projected(staged, ids):
    import xarray as xr

    with xr.open_dataset(
        staged.receipt.path,
        engine="h5netcdf",
        decode_cf=False,
        mask_and_scale=False,
        cache=False,
    ) as dataset:
        contract = inspect_native_channel_dataset(dataset)
        alignment = plan_feature_alignment(dataset.feature_id.values, ids)
        if (
            contract != staged.audit.contract
            or alignment.summary != staged.audit.feature_alignment
        ):
            raise ValueError(
                "Native source contract or feature order changed before projection"
            )
        projected = project_raw_streamflow(dataset.streamflow.values, alignment)
    if _sha256_file(staged.receipt.path) != staged.receipt.sha256:
        raise ValueError("Native source SHA-256 changed while reading discharge")
    return projected


def _write_chunks(stage, raw, segment, ids, objects):
    from numcodecs import Zstd

    codec = Zstd(level=9)
    physical = np.empty((HOURS_PER_BLOCK, REACHES_PER_CHUNK), dtype="<i4")
    for index, begin in enumerate(range(0, SOURCE_REACHES, REACHES_PER_CHUNK)):
        width = min(REACHES_PER_CHUNK, SOURCE_REACHES - begin)
        physical.fill(_FILL)
        physical[: segment.logical_hours, :width] = raw[:, begin : begin + width]
        _write_object(stage, f"streamflow/0.{index}", codec.encode(physical), objects)
    start = (segment.start_utc - FIRST_UTC) // _HOUR
    times = np.arange(start, start + HOURS_PER_BLOCK, dtype="<i8")
    _write_object(stage, "time/0", codec.encode(times), objects)
    _write_object(stage, "feature_id/0", codec.encode(ids), objects)


def _build_segment(work, segment, staged, ids):
    stage = work / "segment.zarr"
    stage.mkdir()
    matrix = np.memmap(
        work / "raw.int32", mode="w+", dtype="<i4", shape=segment.target_shape
    )
    try:
        for index, source in enumerate(staged):
            matrix[index, :] = _read_projected(source, ids)
        matrix.flush()
        objects = {}
        _write_chunks(stage, matrix, segment, ids, objects)
    finally:
        matrix._mmap.close()
    metadata = _metadata(segment)
    for key, value in metadata.items():
        _write_object(stage, key, _json_bytes(value), objects)
    _write_object(
        stage,
        ".zmetadata",
        _json_bytes({"zarr_consolidated_format": 1, "metadata": metadata}),
        objects,
    )
    manifest = {
        "schema": 1,
        "kind": _KIND,
        "status": "complete",
        "source_product": "analysis_assim_no_da",
        "transport_binding": "gcs_generation_response_verified",
        "segment": _segment_record(segment),
        "encoding": _ENCODING,
        "reference_network": {
            "feature_count": SOURCE_REACHES,
            "ordered_feature_id_sha256": ORDERED_FEATURE_ID_SHA256,
        },
        "sources": [asdict(_provenance(source)) for source in staged],
        "objects": objects,
    }
    _write_bytes(stage / _MANIFEST, _json_bytes(manifest))
    for directory in (
        stage / "streamflow",
        stage / "time",
        stage / "feature_id",
        stage,
    ):
        _fsync_directory(directory)
    return inspect_no_da_segment(stage, ids, verify_chunks=True)


def _reuse(output, segment, staged, ids):
    existing = inspect_no_da_segment(output, ids, verify_chunks=True)
    if (
        existing.start_utc != segment.start_utc
        or existing.end_exclusive_utc != segment.end_exclusive_utc
        or existing.sources != tuple(_provenance(source) for source in staged)
    ):
        raise ValueError(
            "Existing continuation belongs to different hours or source generations"
        )
    return replace(existing, disposition="reused_segment")


def materialize_no_da_segment(
    segment: NoDAContinuationSegment,
    staged_sources: Iterable,
    reference_feature_ids,
    output_path: str | Path,
    *,
    min_free_bytes: int = _DEFAULT_MIN_FREE_BYTES,
) -> NoDASegmentReceipt:
    """Build or verify one <=24-hour segment from already staged local sources.

    Every source is revalidated before output creation. Exclusive sibling
    locking and private staging isolate publication; failures remove only this
    invocation's scratch directory. Existing outputs are fully verified before
    reuse, never replaced. No remote requests are made here.
    """
    reservation = required_segment_disk_bytes(segment, min_free_bytes=min_free_bytes)
    ids = _reference_ids(reference_feature_ids)
    output = _output_location(output_path)
    staged = _validated_sources(segment, staged_sources, ids)
    output.parent.mkdir(parents=True, exist_ok=True)
    lock = output.with_name(f".{output.name}.lock")
    try:
        lock.mkdir()
    except FileExistsError as error:
        raise RuntimeError(
            "Active or stale continuation segment lock; review before retrying"
        ) from error
    work = None
    try:
        if output.exists() or output.is_symlink():
            return _reuse(output, segment, staged, ids)
        if shutil.disk_usage(output.parent).free < reservation:
            raise OSError(
                f"Insufficient disk space: continuation requires {reservation} reserved bytes"
            )
        work = Path(
            tempfile.mkdtemp(prefix=f".{output.name}.partial-", dir=output.parent)
        )
        receipt = _build_segment(work, segment, staged, ids)
        if output.exists() or output.is_symlink():
            raise FileExistsError(
                "Continuation destination appeared during publication"
            )
        os.rename(receipt.path, output)
        _fsync_directory(output.parent)
        return replace(
            receipt,
            path=output,
            manifest_path=output / _MANIFEST,
            disposition="published_segment",
        )
    finally:
        if work is not None:
            shutil.rmtree(work)
        lock.rmdir()
