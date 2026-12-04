"""R3a: opt-in native-byte acquisition of one verified NWM 3.0 retrospective block.

Each published block is R1b/R2b-compatible; import into the private global
assembly happens as a separate explicit step. This module deliberately has no
hidden whole-archive download. Preflight performs S3 HEAD/metadata reads only.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Mapping

from .materialize import verify_r1b_block
from .planner import (
    FIRST_UTC,
    HOURS_PER_BLOCK,
    ORDERED_FEATURE_ID_SHA256,
    SOURCE_METADATA_SHA256,
    SOURCE_HOURS,
    SOURCE_REACHES,
    SOURCE_ROOT,
    SourceProfile,
    parse_source_metadata,
)

_MIB = 1024 * 1024
_MAX_OBJECT_BYTES = 64 * _MIB
_MAX_METADATA_BYTES = _MIB
_HASH_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
_MAX_WORKERS = 4


@dataclass(frozen=True)
class SourceObject:
    source_key: str
    local_key: str
    size_bytes: int
    etag: str


@dataclass(frozen=True)
class BlockDownloadPlan:
    index: int
    hours: int
    objects: tuple[SourceObject, ...]
    metadata: dict[str, Any]
    source_metadata_sha256: str
    source_metadata_bytes: int
    source_profile: SourceProfile

    @property
    def compressed_bytes(self) -> int:
        return sum(item.size_bytes for item in self.objects)

    @property
    def block_name(self) -> str:
        return f"nwm30_chrtout_time_chunk_{self.index:04d}.zarr"

    @property
    def first_utc(self):
        return FIRST_UTC + timedelta(hours=self.index * HOURS_PER_BLOCK)

    @property
    def last_utc(self):
        return self.first_utc + timedelta(hours=self.hours - 1)


@dataclass(frozen=True)
class DownloadResult:
    path: Path
    downloaded: int
    reused: int
    compressed_bytes: int
    already_published: bool
    elapsed_seconds: float


def _regular(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError as error:
        raise RuntimeError(f"Missing required file: {path}") from error
    if not stat.S_ISREG(mode):
        raise RuntimeError(f"Expected regular file (no symlink): {path}")


def _directory(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError as error:
        raise RuntimeError(f"Missing required directory: {path}") from error
    if not stat.S_ISDIR(mode):
        raise RuntimeError(f"Expected real directory (no symlink): {path}")


def _ensure_dir(path: Path) -> None:
    if path.exists() or path.is_symlink():
        _directory(path)
    else:
        # Concurrent workers may create the same receipts/data directory.
        # Never accept a symlink even if it appears in that race.
        try:
            path.mkdir()
        except FileExistsError:
            pass
        _directory(path)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for data in iter(lambda: stream.read(_MIB), b""):
            digest.update(data)
    return digest.hexdigest()


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _read_json(path: Path, *, limit: int = 2 * _MIB) -> dict[str, Any]:
    _regular(path)
    if not 0 < path.stat().st_size <= limit:
        raise RuntimeError(f"Invalid JSON file size: {path}")
    result = json.loads(path.read_bytes())
    if not isinstance(result, dict):
        raise RuntimeError(f"Expected JSON object: {path}")
    return result


def _publish_json(path: Path, value: Any) -> None:
    """Idempotent exclusive publication; a conflicting orphan fails closed."""
    data = _json_bytes(value)
    if path.exists() or path.is_symlink():
        current = _read_json(path)
        if current != value:
            raise RuntimeError(f"Conflicting metadata publication: {path}")
        return
    _ensure_dir(path.parent)
    fd, tmp = tempfile.mkstemp(prefix=".metadata-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _etag(info: Mapping[str, Any]) -> str:
    value = info.get("ETag", info.get("etag"))
    if value is None or not str(value).strip():
        raise RuntimeError("Source S3 ETag missing; refusing unpinned transfer")
    return str(value)


def _object_info(fs: Any, source_key: str) -> tuple[int, str]:
    # S3 listings populate s3fs's metadata cache. In particular, the check
    # following a transfer must observe the source again instead of reusing
    # the ETag/size from preflight. Small filesystem adapters need not cache.
    invalidate = getattr(fs, "invalidate_cache", None)
    if callable(invalidate):
        invalidate(source_key)
    info = fs.info(source_key)
    size = int(info["size"])
    if not 0 < size <= _MAX_OBJECT_BYTES:
        raise RuntimeError(f"Unexpected source object size: {source_key}: {size}")
    return size, _etag(info)


def _relative_keys(time_index: int, reach_chunks: int) -> tuple[tuple[str, str], ...]:
    return tuple(
        (f"streamflow/{time_index}.{i}", f"streamflow/0.{i}")
        for i in range(reach_chunks)
    ) + ((f"time/{time_index}", "time/0"), ("feature_id/0", "feature_id/0"))


def _check_plan(plan: BlockDownloadPlan) -> None:
    p = plan.source_profile
    if (
        plan.source_metadata_sha256 != SOURCE_METADATA_SHA256
        or p.source_root != SOURCE_ROOT
        or p.metadata_sha256 != SOURCE_METADATA_SHA256
        or p.reach_count != SOURCE_REACHES
        or p.total_hours != SOURCE_HOURS
        or p.reaches_per_chunk != 30_000
        or p.hours_per_block != HOURS_PER_BLOCK
        or p.time_block_count != 574
        or p.reach_chunk_count != 93
        or not isinstance(plan.index, int)
        or isinstance(plan.index, bool)
        or not 0 <= plan.index < p.time_block_count
        or plan.hours != min(HOURS_PER_BLOCK, p.total_hours - plan.index * HOURS_PER_BLOCK)
        or plan.source_metadata_bytes <= 0
        or len(plan.objects) != p.reach_chunk_count + 2
    ):
        raise ValueError("Unsupported retrospective source or transfer plan")
    expected = _relative_keys(plan.index, p.reach_chunk_count)
    for item, (source, local) in zip(plan.objects, expected):
        if (
            item.source_key != f"{SOURCE_ROOT}/{source}"
            or item.local_key != local
            or not 0 < item.size_bytes <= _MAX_OBJECT_BYTES
            or not item.etag
        ):
            raise ValueError("Unexpected or unbounded source object in transfer plan")


def inspect_native_time_block(fs: Any, time_index: int) -> BlockDownloadPlan:
    """S3 metadata and HEAD only. No discharge GET, no local writes."""
    if not isinstance(time_index, int) or isinstance(time_index, bool) or not 0 <= time_index < 574:
        raise ValueError("time_index must be an integer between 0 and 573")
    source_path = f"{SOURCE_ROOT}/.zmetadata"
    info = fs.info(source_path)
    size = int(info["size"])
    if not 0 < size <= _MAX_METADATA_BYTES:
        raise RuntimeError("Unexpected NOAA consolidated source metadata size")
    with fs.open(source_path, "rb") as file:
        source_bytes = file.read(_MAX_METADATA_BYTES + 1)
    if len(source_bytes) != size:
        raise RuntimeError("NOAA source metadata size changed during read")
    profile = parse_source_metadata(source_bytes)
    metadata = json.loads(source_bytes)["metadata"]
    objects = []
    for remote, local in _relative_keys(time_index, profile.reach_chunk_count):
        path = f"{SOURCE_ROOT}/{remote}"
        length, etag = _object_info(fs, path)
        objects.append(SourceObject(path, local, length, etag))
    plan = BlockDownloadPlan(
        index=time_index,
        hours=min(HOURS_PER_BLOCK, profile.total_hours - time_index * HOURS_PER_BLOCK),
        objects=tuple(objects),
        metadata=metadata,
        source_metadata_sha256=profile.metadata_sha256,
        source_metadata_bytes=len(source_bytes),
        source_profile=profile,
    )
    _check_plan(plan)
    return plan


def _receipt_path(stage: Path, item: SourceObject) -> Path:
    return stage / "_receipts" / (item.local_key.replace("/", "_") + ".json")


def _verify_object(stage: Path, item: SourceObject, source_sha: str) -> dict[str, Any]:
    path = stage / item.local_key
    receipt = _read_json(_receipt_path(stage, item), limit=4096)
    expected = {
        "source_key": item.source_key,
        "source_etag": item.etag,
        "source_metadata_sha256": source_sha,
        "compressed_bytes": item.size_bytes,
    }
    if any(receipt.get(key) != value for key, value in expected.items()):
        raise RuntimeError(f"Source object receipt changed: {item.local_key}")
    digest = receipt.get("sha256")
    if not isinstance(digest, str) or not _HASH_PATTERN.fullmatch(digest):
        raise RuntimeError(f"Malformed SHA-256 in source receipt: {item.local_key}")
    _regular(path)
    if path.stat().st_size != item.size_bytes or _sha256_file(path) != digest:
        raise RuntimeError(f"Local source object SHA-256 mismatch: {item.local_key}")
    return receipt


def _transfer_object(fs: Any, stage: Path, item: SourceObject, source_sha: str) -> tuple[str, dict[str, Any], bool]:
    path = stage / item.local_key
    receipt = _receipt_path(stage, item)
    if any(p.exists() or p.is_symlink() for p in (path, receipt)):
        # Never silently accept orphan bytes or a missing receipt after a crash.
        return item.local_key, _verify_object(stage, item, source_sha), True
    _ensure_dir(path.parent)
    _ensure_dir(receipt.parent)
    fd, tmp = tempfile.mkstemp(prefix=".transfer-", dir=path.parent)
    digest = hashlib.sha256()
    copied = 0
    try:
        with os.fdopen(fd, "wb") as target, fs.open(item.source_key, "rb") as source:
            while chunk := source.read(_MIB):
                copied += len(chunk)
                if copied > item.size_bytes or copied > _MAX_OBJECT_BYTES:
                    raise RuntimeError(f"Source object exceeded expected size: {item.local_key}")
                digest.update(chunk)
                target.write(chunk)
            target.flush()
            os.fsync(target.fileno())
        if copied != item.size_bytes:
            raise RuntimeError(f"Short source transfer: {item.local_key}")
        current_size, current_etag = _object_info(fs, item.source_key)
        if (current_size, current_etag) != (item.size_bytes, item.etag):
            raise RuntimeError(f"NOAA source changed during transfer: {item.local_key}")
        record = {
            "source_key": item.source_key,
            "source_etag": item.etag,
            "source_metadata_sha256": source_sha,
            "compressed_bytes": copied,
            "sha256": digest.hexdigest(),
        }
        os.link(tmp, path)
        _publish_json(receipt, record)
        _verify_object(stage, item, source_sha)
        return item.local_key, record, False
    finally:
        Path(tmp).unlink(missing_ok=True)


def _local_metadata(plan: BlockDownloadPlan) -> dict[str, Any]:
    source = plan.metadata
    included: dict[str, Any] = {
        ".zgroup": json.loads(json.dumps(source[".zgroup"])),
        ".zattrs": json.loads(json.dumps(source.get(".zattrs", {}))),
    }
    for name in ("streamflow", "time", "feature_id"):
        desc = json.loads(json.dumps(source[f"{name}/.zarray"]))
        attrs = json.loads(json.dumps(source[f"{name}/.zattrs"]))
        if name == "streamflow":
            desc["shape"] = [plan.hours, plan.source_profile.reach_count]
            attrs.pop("coordinates", None)
            attrs.pop("grid_mapping", None)
        elif name == "time":
            desc["shape"] = [plan.hours]
        else:
            desc["shape"] = [plan.source_profile.reach_count]
        included[f"{name}/.zarray"] = desc
        included[f"{name}/.zattrs"] = attrs
    return {"zarr_consolidated_format": 1, "metadata": included}


def _validate_flow_samples(stage: Path, plan: BlockDownloadPlan) -> None:
    """Decode only three representative 672×30000 physical chunks."""
    import numpy as np
    from numcodecs import get_codec

    desc = plan.metadata["streamflow/.zarray"]
    codec = get_codec(desc["compressor"])
    for ri in (0, plan.source_profile.reach_chunk_count // 2, plan.source_profile.reach_chunk_count - 1):
        key = f"streamflow/0.{ri}"
        data = (stage / key).read_bytes()
        if len(data) > _MAX_OBJECT_BYTES:
            raise RuntimeError(f"Compressed sample exceeds safety bound: {key}")
        decoded = codec.decode(data)
        required_bytes = HOURS_PER_BLOCK * plan.source_profile.reaches_per_chunk * 4
        if len(decoded) != required_bytes:
            raise RuntimeError(f"Unexpected decoded streamflow chunk length: {key}")
        values = np.frombuffer(decoded, dtype="<i4")
        if not np.issubdtype(values.dtype, np.integer):
            raise RuntimeError("Streamflow source data type is not int32")
        del data, decoded, values


def _validate_local_zarr(path: Path, plan: BlockDownloadPlan) -> None:
    """Open the logical one-block Zarr without loading the discharge matrix."""
    import zarr

    group = zarr.open_group(str(path), mode="r")
    if set(group.array_keys()) != {"streamflow", "time", "feature_id"}:
        raise RuntimeError("Native block contains unexpected Zarr arrays")
    if (
        group["streamflow"].shape != (plan.hours, plan.source_profile.reach_count)
        or group["time"].shape != (plan.hours,)
        or group["feature_id"].shape != (plan.source_profile.reach_count,)
        or int(group["feature_id"][0]) != 101
    ):
        raise RuntimeError("Published native Zarr coordinates/dimensions mismatch")


def _verify_published(plan: BlockDownloadPlan, final: Path) -> None:
    _directory(final)
    complete = _read_json(final / "_source_manifest.json")
    expected_items = {item.local_key: _verify_object(final, item, plan.source_metadata_sha256) for item in plan.objects}
    if (
        complete.get("status") != "complete"
        or complete.get("source_root") != f"s3://{SOURCE_ROOT}"
        or complete.get("source_consolidated_metadata_sha256") != plan.source_metadata_sha256
        or complete.get("source_chunk_time_index") != plan.index
        or complete.get("source_chunk_time_shape") != plan.hours
        or complete.get("objects") != expected_items
        or complete.get("compressed_object_bytes") != plan.compressed_bytes
    ):
        raise RuntimeError("Published native block manifest mismatch")
    verify_r1b_block(final)
    _validate_local_zarr(final, plan)


def acquire_native_time_block(
    fs: Any,
    plan: BlockDownloadPlan,
    output_dir: str | Path,
    *,
    workers: int = 4,
    max_download_gib: float = 2.0,
    report=None,
) -> DownloadResult:
    """Explicitly acquire ONE native block; fail closed on orphan/lock conflicts.

    A transferred block is published only after all object receipts, full byte
    hashes, the ID/time coordinates, sample decoding, and Zarr metadata pass.
    """
    _check_plan(plan)
    if not isinstance(workers, int) or isinstance(workers, bool) or not 1 <= workers <= _MAX_WORKERS:
        raise ValueError("workers must be 1..4")
    if not isinstance(max_download_gib, (float, int)) or isinstance(max_download_gib, bool) or not 0 < max_download_gib <= 8:
        raise ValueError("max_download_gib must be >0 and <=8")
    if plan.compressed_bytes > max_download_gib * 1024**3:
        raise RuntimeError("Native time block exceeds explicit maximum transfer budget")
    started = time.monotonic()
    parent = Path(output_dir)
    if not parent.exists() and not parent.is_symlink():
        parent.mkdir(parents=True)
    _directory(parent)
    final = parent / plan.block_name
    stage = parent / f".{plan.block_name.removesuffix('.zarr')}.partial"
    lock = parent / f".{plan.block_name.removesuffix('.zarr')}.lock"
    try:
        lock.mkdir()
    except FileExistsError as error:
        raise RuntimeError(f"Active or stale source download lock: {lock}") from error
    try:
        if final.exists() or final.is_symlink():
            if stage.exists() or stage.is_symlink():
                raise RuntimeError("Both final and partial source block exist; review required")
            _verify_published(plan, final)
            return DownloadResult(final, 0, len(plan.objects), plan.compressed_bytes, True, time.monotonic() - started)
        if stage.exists() or stage.is_symlink():
            _directory(stage)
        else:
            stage.mkdir()
        complete_manifest = stage / "_source_manifest.json"
        if complete_manifest.exists() or complete_manifest.is_symlink():
            # A process may stop after writing the complete manifest but
            # before renaming the stage. Its counters describe that earlier
            # acquisition attempt; rewriting them as this attempt's reused
            # counts would create a false metadata conflict. Revalidate the
            # exact planned objects and scientific contract, then publish the
            # existing bytes and manifest unchanged.
            _verify_published(plan, stage)
            _validate_flow_samples(stage, plan)
            if final.exists() or final.is_symlink():
                raise RuntimeError("Destination appeared during publication; refusing to replace it")
            os.rename(stage, final)
            return DownloadResult(
                final, 0, len(plan.objects), plan.compressed_bytes, False,
                time.monotonic() - started,
            )
        # Conservative requirement: enough free space for one complete block,
        # even if some chunks in .partial are already verified.
        headroom = int(1.2 * plan.compressed_bytes) + 256 * _MIB
        if shutil.disk_usage(parent).free < headroom:
            raise RuntimeError("Insufficient free disk space for bounded native block transfer")
        results: dict[str, dict[str, Any]] = {}
        downloaded = reused = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(_transfer_object, fs, stage, item, plan.source_metadata_sha256): item
                for item in plan.objects
            }
            for future in concurrent.futures.as_completed(futures):
                key, result, cached = future.result()
                results[key] = result
                reused += int(cached)
                downloaded += int(not cached)
                if report is not None:
                    report(key, downloaded + reused, len(plan.objects), cached)
        results = {item.local_key: _verify_object(stage, item, plan.source_metadata_sha256) for item in plan.objects}
        local_metadata = _local_metadata(plan)
        for key, value in local_metadata["metadata"].items():
            _publish_json(stage / key, value)
        _publish_json(stage / ".zmetadata", local_metadata)
        _validate_flow_samples(stage, plan)
        manifest = {
            "status": "complete",
            "purpose": "R3a production native block acquisition for global retrospective assembly",
            "source_root": f"s3://{SOURCE_ROOT}",
            "source_consolidated_metadata_sha256": plan.source_metadata_sha256,
            "source_consolidated_metadata_bytes": plan.source_metadata_bytes,
            "source_chunk_time_index": plan.index,
            "source_chunk_time_shape": plan.hours,
            "source_reach_shape": plan.source_profile.reach_count,
            "first_utc": plan.first_utc.isoformat(),
            "last_utc": plan.last_utc.isoformat(),
            "ordered_feature_id_sha256": ORDERED_FEATURE_ID_SHA256,
            "variables": ["feature_id", "streamflow", "time"],
            "compressed_object_bytes": plan.compressed_bytes,
            "downloaded_count": downloaded,
            "reused_count": reused,
            "objects": results,
        }
        _publish_json(stage / "_source_manifest.json", manifest)
        # Reverify complete block according to the same contract R2b uses.
        verify_r1b_block(stage)
        _validate_local_zarr(stage, plan)
        if final.exists() or final.is_symlink():
            raise RuntimeError("Destination appeared during publication; refusing to replace it")
        os.rename(stage, final)
        return DownloadResult(final, downloaded, reused, plan.compressed_bytes, False, time.monotonic() - started)
    finally:
        lock.rmdir()
