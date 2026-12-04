"""Assemble a *single* NWM v3.0 retrospective Zarr from verified native blocks.

R2b is intentionally local-only. It imports previously published R1b-style
one-time-chunk Zarr stores by *hard-linking* their original compressed bytes
into a private global staging directory. No downloads, decoding/recompression
of discharge, or second 650 MiB copy are needed.

An incomplete global store is NEVER advertised/openable as a finished Zarr:
Zarr metadata and its public directory appear only after all 574 time chunks
pass a final complete hash scan. R3 will provide production multi-block source
acquisition and integration with this assembler.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np

from .planner import (
    FIRST_UTC,
    HOURS_PER_BLOCK,
    ORDERED_FEATURE_ID_SHA256,
    REACHES_PER_CHUNK,
    SOURCE_HOURS,
    SOURCE_METADATA_SHA256,
    SOURCE_REACHES,
    SOURCE_ROOT,
)

GLOBAL_NAME = "nwm_v3_0_retrospective_streamflow_CONUS.zarr"
_MIB = 1024 * 1024
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_MAX_JSON_BYTES = 2 * _MIB
_MAX_CHUNK_BYTES = 64 * _MIB


@dataclass(frozen=True)
class _Layout:
    hours: int = SOURCE_HOURS
    reaches: int = SOURCE_REACHES
    time_chunk: int = HOURS_PER_BLOCK
    reach_chunk: int = REACHES_PER_CHUNK
    source_root: str = SOURCE_ROOT
    source_metadata_sha: str = SOURCE_METADATA_SHA256
    feature_id_sha: str = ORDERED_FEATURE_ID_SHA256

    @property
    def time_blocks(self) -> int:
        return (self.hours + self.time_chunk - 1) // self.time_chunk

    @property
    def reach_blocks(self) -> int:
        return (self.reaches + self.reach_chunk - 1) // self.reach_chunk

    def hours_in(self, index: int) -> int:
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < self.time_blocks:
            raise ValueError("Source time-chunk index is outside the audited archive")
        return min(self.time_chunk, self.hours - index * self.time_chunk)


# This private constant is patched only by small synthetic offline tests.
_NWM30 = _Layout()


@dataclass(frozen=True)
class VerifiedBlock:
    index: int
    source_path: Path
    object_count: int
    compressed_bytes: int
    source_manifest_sha256: str
    object_receipts: dict[str, dict[str, Any]]
    global_metadata: dict[str, Any]


@dataclass(frozen=True)
class AssemblyStatus:
    completed_blocks: int
    required_blocks: int
    staging_path: Path
    output_path: Path
    published: bool


def _json_bytes(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _read_json(path: Path, *, limit: int = _MAX_JSON_BYTES) -> tuple[dict[str, Any], bytes]:
    _check_regular_file(path)
    if not 0 < path.stat().st_size <= limit:
        raise RuntimeError(f"Missing/oversized JSON file: {path}")
    data = path.read_bytes()
    value = json.loads(data)
    if not isinstance(value, dict):
        raise RuntimeError(f"JSON object expected: {path}")  # noqa: TRY004 - invalid file contents
    return value, data


def _check_regular_file(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError as error:
        raise RuntimeError(f"Missing required object: {path}") from error
    if not stat.S_ISREG(mode):
        raise RuntimeError(f"Regular file required; no symlinks/special files: {path}")


def _check_directory(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError as error:
        raise RuntimeError(f"Missing required directory: {path}") from error
    if not stat.S_ISDIR(mode):
        raise RuntimeError(f"Real directory required; no symlinks: {path}")


def _prepare_real_directory(path: Path) -> None:
    """Create a missing directory, but never traverse a symlink as its final component."""
    if path.exists() or path.is_symlink():
        _check_directory(path)
    else:
        path.mkdir()
        _check_directory(path)


def _hash_file(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(_MIB), b""):
            result.update(block)
    return result.hexdigest()


def _expected_names(layout: _Layout) -> tuple[str, ...]:
    return tuple(f"streamflow/0.{r}" for r in range(layout.reach_blocks)) + (
        "time/0", "feature_id/0",
    )


def _native_descriptor_check(metadata: Mapping[str, Any], hours: int, layout: _Layout) -> None:
    group = metadata.get(".zgroup")
    arrays = ("streamflow", "time", "feature_id")
    if group != {"zarr_format": 2} or set(metadata) != (
        {".zgroup", ".zattrs"}
        | {f"{name}/{suffix}" for name in arrays for suffix in (".zarray", ".zattrs")}
    ):
        raise RuntimeError("R1b Zarr metadata has unexpected arrays or group descriptors")
    flow = metadata["streamflow/.zarray"]
    clock = metadata["time/.zarray"]
    ids = metadata["feature_id/.zarray"]
    fa = metadata["streamflow/.zattrs"]
    ta = metadata["time/.zattrs"]
    ia = metadata["feature_id/.zattrs"]
    if not all(isinstance(item, dict) for item in (flow, clock, ids, fa, ta, ia, metadata[".zattrs"])):
        raise RuntimeError("Zarr array descriptors and attributes must be JSON objects")
    for desc in (flow, clock, ids):
        if (
            desc.get("zarr_format") != 2
            or desc.get("filters") not in (None, [])
            or desc.get("order") != "C"
            or desc.get("dimension_separator") not in (None, ".")
            or desc.get("compressor") != {"id": "zstd", "level": 9}
        ):
            raise RuntimeError("Unexpected Zarr version/compression/encoding")
    if not (
        flow.get("shape") == [hours, layout.reaches]
        and flow.get("chunks") == [layout.time_chunk, layout.reach_chunk]
        and flow.get("dtype") == "<i4"
        and flow.get("fill_value") == -999900
        and clock.get("shape") == [hours]
        and clock.get("chunks") == [layout.time_chunk]
        and clock.get("dtype") == "<i8"
        and clock.get("fill_value") is None
        and ids.get("shape") == [layout.reaches]
        and ids.get("chunks") == [layout.reaches]
        and ids.get("dtype") == "<i8"
        and ids.get("fill_value") is None
        and fa.get("_ARRAY_DIMENSIONS") == ["time", "feature_id"]
        and fa.get("missing_value") == -999900
        and fa.get("units") == "m3 s-1"
        and fa.get("add_offset") == 0
        and fa.get("scale_factor") == 0.009999999776482582
        and "coordinates" not in fa
        and "grid_mapping" not in fa
        and ta.get("_ARRAY_DIMENSIONS") == ["time"]
        and ta.get("units") == "hours since 1979-02-01T01:00:00"
        and ta.get("calendar") == "proleptic_gregorian"
        and ia.get("_ARRAY_DIMENSIONS") == ["feature_id"]
    ):
        raise RuntimeError("R1b Zarr dimensions or scientific encoding mismatch")


def _global_metadata(local_meta: Mapping[str, Any], hours: int, layout: _Layout) -> dict[str, Any]:
    if local_meta.get("zarr_consolidated_format") != 1 or not isinstance(local_meta.get("metadata"), dict):
        raise RuntimeError("Expected consolidated Zarr v2 block metadata")
    metadata = local_meta["metadata"]
    _native_descriptor_check(metadata, hours, layout)
    # Use JSON serialization for deep copy; retain the original compressed-byte codec.
    result = json.loads(json.dumps(local_meta))
    result["metadata"]["streamflow/.zarray"]["shape"] = [layout.hours, layout.reaches]
    result["metadata"]["time/.zarray"]["shape"] = [layout.hours]
    return result


def _decode_coordinate(block_path: Path, name: str, descriptor: dict[str, Any]) -> np.ndarray:
    from numcodecs import get_codec

    path = block_path / name / "0"
    _check_regular_file(path)
    data = path.read_bytes()
    if len(data) > _MAX_CHUNK_BYTES:
        raise RuntimeError("Coordinate chunk exceeds audit bound")
    decompressed = get_codec(descriptor["compressor"]).decode(data)
    values = np.frombuffer(decompressed, dtype=np.dtype(descriptor["dtype"]))
    if values.size != descriptor["chunks"][0]:
        raise RuntimeError(f"Wrong decoded coordinate chunk shape: {name}")
    return values


def verify_r1b_block(path: str | Path) -> VerifiedBlock:
    """Verify every R1b object SHA and receipt, plus time/feature science.

    Does not contact NOAA or write to disk. This is intentionally more rigorous
    than R2a's metadata-only MANIFEST_MATCH_UNVERIFIED status.
    """
    layout = _NWM30
    block_path = Path(path)
    _check_directory(block_path)
    manifest, manifest_bytes = _read_json(block_path / "_source_manifest.json")
    index = manifest.get("source_chunk_time_index")
    hours = layout.hours_in(index)
    local_meta, _ = _read_json(block_path / ".zmetadata")
    global_meta = _global_metadata(local_meta, hours, layout)
    objects = manifest.get("objects")
    if not isinstance(objects, dict) or set(objects) != set(_expected_names(layout)):
        raise RuntimeError("R1b source manifest inventory mismatch")
    first = FIRST_UTC + timedelta(hours=index * layout.time_chunk)
    last = first + timedelta(hours=hours - 1)
    if not (
        manifest.get("status") == "complete"
        and manifest.get("source_root") == f"s3://{layout.source_root}"
        and manifest.get("source_consolidated_metadata_sha256") == layout.source_metadata_sha
        and manifest.get("source_chunk_time_shape") == hours
        and manifest.get("source_reach_shape") == layout.reaches
        and manifest.get("ordered_feature_id_sha256") == layout.feature_id_sha
        and sorted(manifest.get("variables", [])) == ["feature_id", "streamflow", "time"]
        and manifest.get("first_utc") == first.isoformat()
        and manifest.get("last_utc") == last.isoformat()
    ):
        raise RuntimeError("R1b manifest version, time, or network mismatch")

    total = 0
    checked: dict[str, dict[str, Any]] = {}
    for local_key in _expected_names(layout):
        record = objects[local_key]
        if not isinstance(record, dict):
            raise RuntimeError(f"Invalid source receipt: {local_key}")  # noqa: TRY004 - invalid file contents
        source_key = (
            f"{layout.source_root}/streamflow/{index}.{local_key.split('.')[-1]}"
            if local_key.startswith("streamflow/")
            else f"{layout.source_root}/time/{index}"
            if local_key == "time/0"
            else f"{layout.source_root}/feature_id/0"
        )
        length = record.get("compressed_bytes")
        sha = record.get("sha256")
        if not (
            record.get("source_key") == source_key
            and record.get("source_metadata_sha256") == layout.source_metadata_sha
            and type(length) is int and 0 < length <= _MAX_CHUNK_BYTES
            and isinstance(sha, str) and _SHA.fullmatch(sha)
        ):
            raise RuntimeError(f"Malformed source object receipt: {local_key}")
        receipt_path = block_path / "_receipts" / (local_key.replace("/", "_") + ".json")
        receipt, _ = _read_json(receipt_path, limit=4096)
        if receipt != record:
            raise RuntimeError(f"R1b per-object receipt mismatch: {local_key}")
        obj_path = block_path / local_key
        _check_regular_file(obj_path)
        if obj_path.stat().st_size != length or _hash_file(obj_path) != sha:
            raise RuntimeError(f"R1b object failed SHA-256 verification: {local_key}")
        total += length
        # Never carry source local path into the recipient dataset metadata.
        new_key = (
            f"streamflow/{index}.{local_key.split('.')[-1]}"
            if local_key.startswith("streamflow/")
            else f"time/{index}"
            if local_key == "time/0"
            else "feature_id/0"
        )
        checked[new_key] = {"sha256": sha, "bytes": length}

    if manifest.get("compressed_object_bytes") != total:
        raise RuntimeError("R1b manifest compressed byte sum mismatch")
    arrays = local_meta["metadata"]
    times = _decode_coordinate(block_path, "time", arrays["time/.zarray"])
    valid_times = times[:hours]
    expected = np.arange(index * layout.time_chunk, index * layout.time_chunk + hours, dtype="<i8")
    if not np.array_equal(valid_times, expected):
        raise RuntimeError("R1b stored UTC hour coordinates do not match source indices")
    ids = _decode_coordinate(block_path, "feature_id", arrays["feature_id/.zarray"])
    if hashlib.sha256(ids.astype("<i8", copy=False).tobytes()).hexdigest() != layout.feature_id_sha:
        raise RuntimeError("R1b stored feature-ID sequence differs from audited NWM v3.0")
    return VerifiedBlock(
        index=index,
        source_path=block_path,
        object_count=len(objects),
        compressed_bytes=total,
        source_manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
        object_receipts=checked,
        global_metadata=global_meta,
    )


def _locations(parent: Path) -> tuple[Path, Path, Path]:
    return (
        parent / GLOBAL_NAME,
        parent / f".{GLOBAL_NAME}.partial",
        parent / f".{GLOBAL_NAME}.lock",
    )


def _read_stage_profile(stage: Path) -> dict[str, Any]:
    profile, _ = _read_json(stage / "_assembly_profile.json")
    if profile.get("source_metadata_sha256") != _NWM30.source_metadata_sha:
        raise RuntimeError("Global staging source metadata identity mismatch")
    if (
        profile.get("status") != "incomplete"
        or profile.get("global_name") != GLOBAL_NAME
        or type(profile.get("required_blocks")) is not int
        or profile.get("required_blocks") != _NWM30.time_blocks
    ):
        raise RuntimeError("Global staging layout mismatch")
    metadata, _ = _read_json(stage / "_planned_zmetadata.json")
    _validate_global_metadata(metadata)
    # Earlier R2b checkpoints did not record this digest. They remain readable
    # after the complete scientific descriptor check above; all new stages bind
    # the complete planned metadata, including descriptive attributes.
    digest = profile.get("planned_metadata_sha256")
    if digest is not None and digest != hashlib.sha256(_json_bytes(metadata)).hexdigest():
        raise RuntimeError("Global planned metadata SHA-256 mismatch")
    return metadata


def _validate_global_metadata(metadata: Mapping[str, Any]) -> None:
    if (
        metadata.get("zarr_consolidated_format") != 1
        or not isinstance(metadata.get("metadata"), dict)
    ):
        raise RuntimeError("Expected complete consolidated global Zarr v2 metadata")
    _native_descriptor_check(metadata["metadata"], _NWM30.hours, _NWM30)



def _check_published_manifest(final: Path) -> None:
    """Presence/schema check only; not a substitute for finalization hash scanning."""
    record, _ = _read_json(final / "_complete_manifest.json")
    zmeta, _ = _read_json(final / ".zmetadata")
    _validate_global_metadata(zmeta)
    if not (
        record.get("status") == "complete"
        and record.get("source_root") == f"s3://{_NWM30.source_root}"
        and record.get("source_metadata_sha256") == _NWM30.source_metadata_sha
        and record.get("ordered_feature_id_sha256") == _NWM30.feature_id_sha
        and record.get("shape") == [_NWM30.hours, _NWM30.reaches]
        and record.get("time_chunks") == _NWM30.time_blocks
        and record.get("reach_chunks") == _NWM30.reach_blocks
        and zmeta.get("metadata", {}).get("streamflow/.zarray", {}).get("shape") == [
            _NWM30.hours, _NWM30.reaches
        ]
    ):
        raise RuntimeError("Published Zarr completion manifest/metadata mismatches audited NWM")
    digest = record.get("zmetadata_sha256")
    if digest is not None and digest != hashlib.sha256(_json_bytes(zmeta)).hexdigest():
        raise RuntimeError("Published Zarr metadata SHA-256 mismatch")

def inspect_assembly(destination_parent: str | Path) -> AssemblyStatus:
    """Read only receipt count/status; not a substitute for checksum auditing."""
    parent = Path(destination_parent)
    final, stage, lock = _locations(parent)
    if lock.exists() or lock.is_symlink():
        raise RuntimeError("A materialization lock (possibly stale) exists; review before continuing")
    if final.exists() or final.is_symlink():
        _check_directory(final)
        if stage.exists() or stage.is_symlink():
            raise RuntimeError("Both staging and final output exist; manual review required")
        _check_published_manifest(final)
        return AssemblyStatus(_NWM30.time_blocks, _NWM30.time_blocks, stage, final, True)
    if stage.exists() or stage.is_symlink():
        _check_directory(stage)
        _read_stage_profile(stage)
        receipts_dir = stage / "_block_receipts"
        _check_directory(receipts_dir)
        names = [p.name for p in receipts_dir.iterdir()]
        for name in names:
            _check_regular_file(receipts_dir / name)
            if not re.fullmatch(r"\d{4}\.json", name):
                raise RuntimeError("Unexpected receipt entry in global staging directory")
            if int(name[:4]) >= _NWM30.time_blocks:
                raise RuntimeError("Global staging includes an out-of-bounds receipt")
        return AssemblyStatus(len(names), _NWM30.time_blocks, stage, final, False)
    return AssemblyStatus(0, _NWM30.time_blocks, stage, final, False)


def _write_new(path: Path, contents: bytes) -> None:
    """Write a new file atomically; never overwrite existing data."""
    _prepare_real_directory(path.parent)
    fd, name = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(contents)
            file.flush()
            os.fsync(file.fileno())
        os.link(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _ensure_new_or_matching(path: Path, contents: bytes) -> None:
    """Permit an interrupted metadata publication to resume without overwrites."""
    if path.exists() or path.is_symlink():
        _check_regular_file(path)
        if path.read_bytes() != contents:
            raise RuntimeError(f"Conflicting existing publication metadata: {path}")
    else:
        _write_new(path, contents)


def _link_verified(source: Path, destination: Path, receipt: dict[str, Any]) -> None:
    _check_directory(source.parent)
    _check_regular_file(source)
    _prepare_real_directory(destination.parent)
    if destination.exists() or destination.is_symlink():
        _check_regular_file(destination)
        # Allows recovery of a crash after hard-link publication but before the
        # block's completion receipt was published.
        if (
            destination.stat().st_size != receipt["bytes"]
            or _hash_file(destination) != receipt["sha256"]
        ):
            raise RuntimeError(f"Unverified/orphaned global chunk conflicts: {destination}")
        return
    try:
        os.link(source, destination)
    except OSError as error:
        raise RuntimeError(
            f"Hard-link import failed (source and output must be on same filesystem): {error}"
        ) from error


def _receipt_path(stage: Path, index: int) -> Path:
    return stage / "_block_receipts" / f"{index:04d}.json"


def _verify_global_receipt(
    stage: Path, record: Mapping[str, Any], *, expected_index: int | None = None,
) -> None:
    items = record.get("objects")
    if not isinstance(items, dict):
        raise RuntimeError("Invalid global block receipt contents")  # noqa: TRY004 - invalid file contents
    index = record.get("time_chunk_index")
    manifest_sha = record.get("source_manifest_sha256")
    if (
        type(index) is not int
        or not 0 <= index < _NWM30.time_blocks
        or (expected_index is not None and index != expected_index)
        or record.get("status") != "verified"
        or record.get("source_metadata_sha256") != _NWM30.source_metadata_sha
        or not isinstance(manifest_sha, str)
        or not _SHA.fullmatch(manifest_sha)
        or type(record.get("hours")) is not int
    ):
        raise RuntimeError("Global block receipt source, time index, or provenance mismatch")
    expected = {
        f"streamflow/{index}.{r}" for r in range(_NWM30.reach_blocks)
    } | {f"time/{index}", "feature_id/0"}
    if set(items) != expected or _NWM30.hours_in(index) != record.get("hours"):
        raise RuntimeError("Global block receipt inventory or time index mismatch")
    for relative, data in items.items():
        if (
            not isinstance(data, dict)
            or set(data) != {"sha256", "bytes"}
            or type(data.get("bytes")) is not int
            or not 0 < data["bytes"] <= _MAX_CHUNK_BYTES
            or not isinstance(data.get("sha256"), str)
            or not _SHA.fullmatch(data["sha256"])
        ):
            raise RuntimeError("Invalid global object receipt schema")
        path = stage / relative
        _check_directory(path.parent)
        _check_regular_file(path)
        if path.stat().st_size != data["bytes"] or _hash_file(path) != data["sha256"]:
            raise RuntimeError(f"Global compressed bytes altered: {relative}")


def _lock(parent: Path) -> Path:
    _, _, lock = _locations(parent)
    try:
        lock.mkdir()
    except FileExistsError as error:
        raise RuntimeError(f"Active or stale global assembly lock: {lock}") from error
    return lock


def import_verified_r1b_block(source_block: str | Path, destination_parent: str | Path) -> AssemblyStatus:
    """Import one verified native block without copying or decoding discharge.

    Requires --explicit user intent at the CLI. Does not publish a global Zarr
    until all historical blocks exist and a separate finalization succeeds.
    """
    verified = verify_r1b_block(source_block)  # Read-only; fail before destination writes.
    parent = Path(destination_parent)
    if not parent.exists() and not parent.is_symlink():
        parent.mkdir(parents=True)
    _check_directory(parent)
    final, stage, _ = _locations(parent)
    lock = _lock(parent)
    try:
        if final.exists() or final.is_symlink():
            raise RuntimeError("Final global Zarr already exists; refusing to change it")
        if not stage.exists() and not stage.is_symlink():
            stage.mkdir()
            (stage / "_block_receipts").mkdir()
            _write_new(stage / "_assembly_profile.json", _json_bytes({
                "status": "incomplete",
                "global_name": GLOBAL_NAME,
                "source_metadata_sha256": _NWM30.source_metadata_sha,
                "required_blocks": _NWM30.time_blocks,
                "planned_metadata_sha256": hashlib.sha256(_json_bytes(verified.global_metadata)).hexdigest(),
            }))
            _write_new(stage / "_planned_zmetadata.json", _json_bytes(verified.global_metadata))
        else:
            _check_directory(stage)
            _check_directory(stage / "_block_receipts")
            metadata = _read_stage_profile(stage)
            if _json_bytes(metadata) != _json_bytes(verified.global_metadata):
                raise RuntimeError("Inconsistent NWM encoding/metadata across source blocks")
        existing_receipt = _receipt_path(stage, verified.index)
        record = {
            "status": "verified",
            "time_chunk_index": verified.index,
            "hours": _NWM30.hours_in(verified.index),
            "source_manifest_sha256": verified.source_manifest_sha256,
            "source_metadata_sha256": _NWM30.source_metadata_sha,
            "objects": verified.object_receipts,
        }
        if existing_receipt.exists() or existing_receipt.is_symlink():
            previous, _ = _read_json(existing_receipt)
            if previous != record:
                raise RuntimeError("Existing time-block receipt differs from verified input")
            _verify_global_receipt(stage, previous, expected_index=verified.index)
        else:
            if verified.source_path.stat().st_dev != stage.stat().st_dev:
                raise RuntimeError("Source and assembly reside on different filesystems; hardlink not possible")
            for relative, data in verified.object_receipts.items():
                local = (
                    f"streamflow/0.{relative.split('.')[-1]}"
                    if relative.startswith("streamflow/")
                    else "time/0"
                    if relative.startswith("time/")
                    else "feature_id/0"
                )
                _link_verified(verified.source_path / local, stage / relative, data)
            _verify_global_receipt(stage, record, expected_index=verified.index)
            _write_new(existing_receipt, _json_bytes(record))
        return inspect_assembly_unlocked(parent)
    finally:
        lock.rmdir()


def inspect_assembly_unlocked(parent: Path) -> AssemblyStatus:
    """Private equivalent of inspect_assembly usable while own lock exists."""
    final, stage, _ = _locations(parent)
    if final.exists() or final.is_symlink():
        _check_directory(final)
        _check_published_manifest(final)
        return AssemblyStatus(_NWM30.time_blocks, _NWM30.time_blocks, stage, final, True)
    if not stage.exists() and not stage.is_symlink():
        return AssemblyStatus(0, _NWM30.time_blocks, stage, final, False)
    _check_directory(stage)
    _read_stage_profile(stage)
    receipts_dir = stage / "_block_receipts"
    _check_directory(receipts_dir)
    entries = list(receipts_dir.iterdir())
    for entry in entries:
        _check_regular_file(entry)
        if not re.fullmatch(r"\d{4}\.json", entry.name) or int(entry.name[:4]) >= _NWM30.time_blocks:
            raise RuntimeError("Unexpected global receipt entry")
    return AssemblyStatus(len(entries), _NWM30.time_blocks, stage, final, False)


def verify_imported_blocks(destination_parent: str | Path) -> tuple[int, ...]:
    """Rehash all imported checkpoints without downloading or changing files.

    The receipt filename must agree with its embedded source time-block index.
    This audit verifies recorded compressed-byte hashes and scientific metadata;
    it does not fetch independent NOAA hashes or re-decode every flow chunk.
    Call while holding the runner lock and do not run another assembler writer.
    """
    status = inspect_assembly(destination_parent)
    if status.completed_blocks == 0:
        return ()
    root = status.output_path if status.published else status.staging_path
    receipts = root / "_block_receipts"
    _check_directory(receipts)
    entries = sorted(receipts.iterdir())
    checked: list[int] = []
    feature_record = None
    for entry in entries:
        _check_regular_file(entry)
        if not re.fullmatch(r"\d{4}\.json", entry.name):
            raise RuntimeError("Unexpected global receipt entry")
        index = int(entry.name[:4])
        record, _ = _read_json(entry, limit=32 * 1024)
        _verify_global_receipt(root, record, expected_index=index)
        current = record["objects"]["feature_id/0"]
        if feature_record is not None and current != feature_record:
            raise RuntimeError("Global feature_id changed between time blocks")
        feature_record = current
        checked.append(index)
    if status.published and tuple(checked) != tuple(range(_NWM30.time_blocks)):
        raise RuntimeError("Published global block receipt inventory is incomplete")
    return tuple(checked)


def finalize_full_retrospective(destination_parent: str | Path) -> AssemblyStatus:
    """Publish only an entirely present, fully rehashed 1979–2023 global Zarr."""
    parent = Path(destination_parent)
    _check_directory(parent)
    final, stage, _ = _locations(parent)
    lock = _lock(parent)
    try:
        if final.exists() or final.is_symlink():
            raise RuntimeError("Final output already exists; refusing replacement")
        _check_directory(stage)
        global_meta = _read_stage_profile(stage)
        receipts = stage / "_block_receipts"
        _check_directory(receipts)
        existing = {p.name for p in receipts.iterdir()}
        expected = {f"{index:04d}.json" for index in range(_NWM30.time_blocks)}
        if existing != expected:
            raise RuntimeError(
                f"Global archive incomplete: {len(existing)}/{_NWM30.time_blocks} "
                "verified time blocks; finalization refused"
            )
        feature_record = None
        for index in range(_NWM30.time_blocks):
            receipt, _ = _read_json(_receipt_path(stage, index), limit=32 * 1024)
            if (
                receipt.get("source_metadata_sha256") != _NWM30.source_metadata_sha
                or receipt.get("status") != "verified"
            ):
                raise RuntimeError("Incompatible global time-block manifest")
            _verify_global_receipt(stage, receipt, expected_index=index)
            current = receipt["objects"]["feature_id/0"]
            if feature_record is not None and current != feature_record:
                raise RuntimeError("Global feature_id changed between time blocks")
            feature_record = current
        for key, value in global_meta["metadata"].items():
            _ensure_new_or_matching(stage / key, _json_bytes(value))
        _ensure_new_or_matching(stage / ".zmetadata", _json_bytes(global_meta))
        _ensure_new_or_matching(stage / "_complete_manifest.json", _json_bytes({
            "status": "complete",
            "source_root": f"s3://{_NWM30.source_root}",
            "source_metadata_sha256": _NWM30.source_metadata_sha,
            "ordered_feature_id_sha256": _NWM30.feature_id_sha,
            "nwm_version": "3.0",
            "variable": "streamflow",
            "shape": [_NWM30.hours, _NWM30.reaches],
            "time_chunks": _NWM30.time_blocks,
            "reach_chunks": _NWM30.reach_blocks,
            "zmetadata_sha256": hashlib.sha256(_json_bytes(global_meta)).hexdigest(),
            "scientific_values": "native int32 with original NOAA scale_factor and fill_value",
        }))
        # A Zarr reader must not see an unfinished global array as published.
        # The public path does not exist until all receipt scans succeeded.
        if final.exists() or final.is_symlink():
            raise RuntimeError("Global destination appeared during finalization")
        os.rename(stage, final)
        return AssemblyStatus(_NWM30.time_blocks, _NWM30.time_blocks, stage, final, True)
    finally:
        lock.rmdir()
