"""R3b: bounded, resumable batches of verified NWM retrospective time blocks.

Planning only reads NOAA source metadata/object HEADs and local receipts; it never
writes streamflow. Execution must be explicit, is capped to <=4 new blocks,
and imports each complete block into the R2b private global Zarr staging area.

Existing global receipts are *not* fully rehashed during preflight: they are
manifest-consistent checkpoints, not a substitute for R2b's final full scan.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .acquire import (
    BlockDownloadPlan,
    DownloadResult,
    acquire_native_time_block,
    inspect_native_time_block,
)
from .catalog import inspect_local_catalog
from .materialize import (
    GLOBAL_NAME,
    AssemblyStatus,
    import_verified_r1b_block,
    inspect_assembly,
)
from .planner import (
    SOURCE_METADATA_SHA256,
    SOURCE_ROOT,
    RetrospectivePlan,
    SourceProfile,
    parse_source_metadata,
    plan_retrospective_range,
)

_GIB = 1024**3
_MAX_PREVIEW_BLOCKS = 4
_MAX_TOTAL_GIB = 8.0
_SHA = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class PreparedBlock:
    index: int
    native: BlockDownloadPlan
    local_status: str


@dataclass(frozen=True)
class BatchPreflight:
    period: RetrospectivePlan
    selected: tuple[PreparedBlock, ...]
    existing_imported: tuple[int, ...]
    pending_unselected: tuple[int, ...]
    total_source_bytes: int
    max_blocks: int
    max_total_gib: float
    max_block_gib: float
    blocks_dir: Path
    global_dir: Path
    global_status: AssemblyStatus


@dataclass(frozen=True)
class BatchResult:
    processed: tuple[int, ...]
    downloaded_objects: int
    reused_objects: int
    newly_imported: int
    global_status: AssemblyStatus


def load_source_profile(fs: Any) -> SourceProfile:
    """Read only NOAA's pinned small consolidated metadata; never read flow chunks."""
    key = f"{SOURCE_ROOT}/.zmetadata"
    info = fs.info(key)
    size = int(info["size"])
    if not 0 < size <= 1024 * 1024:
        raise RuntimeError("Source metadata exceeds bounded 1 MiB audit limit")
    with fs.open(key, "rb") as handle:
        blob = handle.read(1024 * 1024 + 1)
    if len(blob) != size:
        raise RuntimeError("NOAA source metadata changed during read")
    return parse_source_metadata(blob)


def _validate_controls(max_blocks: int, max_total_gib: float, max_block_gib: float) -> None:
    if type(max_blocks) is not int or not 1 <= max_blocks <= _MAX_PREVIEW_BLOCKS:
        raise ValueError("max_blocks must be an integer from 1 to 4")
    for name, number, ceiling in (
        ("max_total_gib", max_total_gib, _MAX_TOTAL_GIB),
        ("max_block_gib", max_block_gib, 8.0),
    ):
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            raise ValueError(f"{name} must be a finite positive number")
        if not math.isfinite(number) or not 0 < number <= ceiling:
            raise ValueError(f"{name} must be >0 and <={ceiling}")


def _verified_global_receipt_presence(global_dir: Path, index: int, hours: int) -> bool:
    """Metadata-only receipt inspection, NOT a full SHA-256 scan of its chunks.

    A consistent receipt was written by R2b after verifying the linked chunks.
    Never claim that this revalidates the bytes. Full validation happens when
    the complete archive is finalized by R2b.
    """
    stage = global_dir / f".{GLOBAL_NAME}.partial"
    path = stage / "_block_receipts" / f"{index:04d}.json"
    if not path.exists() and not path.is_symlink():
        return False
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= 32768:
        raise RuntimeError(f"Unsafe global block receipt: {path}")
    try:
        record = json.loads(path.read_bytes())
    except (OSError, ValueError) as error:
        raise RuntimeError(f"Invalid global block receipt: {path}") from error
    expected_objects = {f"streamflow/{index}.{i}" for i in range(93)} | {
        f"time/{index}",
        "feature_id/0",
    }
    if not (
        isinstance(record, dict)
        and record.get("status") == "verified"
        and type(record.get("time_chunk_index")) is int
        and record["time_chunk_index"] == index
        and record.get("hours") == hours
        and record.get("source_metadata_sha256") == SOURCE_METADATA_SHA256
        and isinstance(record.get("source_manifest_sha256"), str)
        and _SHA.fullmatch(record["source_manifest_sha256"])
        and isinstance(record.get("objects"), dict)
        and set(record["objects"]) == expected_objects
    ):
        raise RuntimeError(f"Incompatible global block receipt: {path}")
    for item in record["objects"].values():
        if not (
            isinstance(item, dict)
            and set(item) == {"sha256", "bytes"}
            and isinstance(item["sha256"], str)
            and _SHA.fullmatch(item["sha256"])
            and type(item["bytes"]) is int
            and 0 < item["bytes"] <= 64 * 1024**2
        ):
            raise RuntimeError(f"Malformed global block object receipt: {path}")
    return True


def _read_local_condition(blocks_dir: Path, index: int, catalog_status: str) -> str:
    """Allow R3a to resume a lone partial block; reject locks/ambiguous paths."""
    name = f"nwm30_chrtout_time_chunk_{index:04d}"
    partial = blocks_dir / f".{name}.partial"
    lock = blocks_dir / f".{name}.lock"
    final = blocks_dir / f"{name}.zarr"
    if lock.exists() or lock.is_symlink():
        raise RuntimeError(f"Existing source lock requires review: {lock}")
    if catalog_status == "REVIEW_REQUIRED":
        if (
            partial.is_dir()
            and not partial.is_symlink()
            and not final.exists()
            and not final.is_symlink()
        ):
            return "PARTIAL_RESUME_R3A_WILL_VALIDATE"
        raise RuntimeError(f"Conflicting/unsafe local source block requires review: {final}")
    return catalog_status


def prepare_retrospective_batch(
    fs: Any,
    period: RetrospectivePlan,
    blocks_dir: str | Path,
    global_dir: str | Path,
    *,
    max_blocks: int = 1,
    max_total_gib: float = 2.0,
    max_block_gib: float = 2.0,
) -> BatchPreflight:
    """Preflight up to four pending blocks. Remote HEADs only, no flow GET/writes.

    Excluded already-imported blocks have *manifest-consistent* receipts, not
    a repeated checksum validation. Missing blocks beyond max_blocks are
    deferred to the next explicit invocation.
    """
    _validate_controls(max_blocks, max_total_gib, max_block_gib)
    if (
        period.source.metadata_sha256 != SOURCE_METADATA_SHA256
        or period.source.source_root != SOURCE_ROOT
        or not period.blocks
    ):
        raise ValueError("Unsupported or empty retrospective plan")
    blocks_dir, global_dir = Path(blocks_dir), Path(global_dir)
    global_status = inspect_assembly(global_dir)
    existing_imported: list[int] = []
    selected: list[PreparedBlock] = []
    deferred: list[int] = []
    catalog = inspect_local_catalog(period, blocks_dir)
    total_bytes = 0
    for block, entry in zip(period.blocks, catalog, strict=True):
        if global_status.published or _verified_global_receipt_presence(global_dir, block.index, block.hours):
            existing_imported.append(block.index)
            continue
        if len(selected) >= max_blocks:
            deferred.append(block.index)
            continue
        local_status = _read_local_condition(blocks_dir, block.index, entry.status)
        native = inspect_native_time_block(fs, block.index)
        if native.hours != block.hours:
            raise RuntimeError("Remote source hours differ from the planner")
        if native.compressed_bytes > max_block_gib * _GIB:
            raise RuntimeError(f"Block {block.index} exceeds max_block_gib safety budget")
        total_bytes += native.compressed_bytes
        selected.append(PreparedBlock(block.index, native, local_status))
    if total_bytes > max_total_gib * _GIB:
        raise RuntimeError(
            f"Selected {len(selected)} blocks require {total_bytes / _GIB:.3f} GiB "
            f"but per-run cap is {max_total_gib:.3f} GiB. "
            "Reduce --max-blocks or explicitly increase --max-total-gib."
        )
    return BatchPreflight(
        period=period,
        selected=tuple(selected),
        existing_imported=tuple(existing_imported),
        pending_unselected=tuple(deferred),
        total_source_bytes=total_bytes,
        max_blocks=max_blocks,
        max_total_gib=max_total_gib,
        max_block_gib=max_block_gib,
        blocks_dir=blocks_dir,
        global_dir=global_dir,
        global_status=global_status,
    )


def execute_retrospective_batch(
    fs: Any,
    preflight: BatchPreflight,
    *,
    workers: int = 4,
    report=None,
) -> BatchResult:
    """Explicit bounded execution; verify then import one source block at a time.

    No finalization. Partial/locked/conflicting source blocks are never deleted.
    A failed later block leaves previously imported blocks safely committed.
    """
    _validate_controls(preflight.max_blocks, preflight.max_total_gib, preflight.max_block_gib)
    if type(workers) is not int or not 1 <= workers <= 4:
        raise ValueError("workers must be 1..4")
    if len(preflight.selected) > preflight.max_blocks:
        raise ValueError("Preflight exceeds its own block cap")
    if sum(x.native.compressed_bytes for x in preflight.selected) != preflight.total_source_bytes:
        raise ValueError("Preflight transfer budget altered")
    if preflight.total_source_bytes > preflight.max_total_gib * _GIB:
        raise ValueError("Preflight transfer budget exceeded")
    if preflight.global_status.published:
        return BatchResult((), 0, 0, 0, inspect_assembly(preflight.global_dir))
    current = inspect_assembly(preflight.global_dir)
    if current.published:
        raise RuntimeError("Global output changed since preflight")
    if current.completed_blocks != preflight.global_status.completed_blocks:
        raise RuntimeError("Global receipt inventory changed since preflight; replan")
    processed: list[int] = []
    transferred = reused = 0
    for item in preflight.selected:
        # R3a revalidates the scientific block and SHA-256 on both fresh and
        # reused local publications. It also enforces its own per-block cap.
        result: DownloadResult = acquire_native_time_block(
            fs,
            item.native,
            preflight.blocks_dir,
            workers=workers,
            max_download_gib=preflight.max_block_gib,
        )
        imported = import_verified_r1b_block(result.path, preflight.global_dir)
        if imported.published:
            raise RuntimeError("Unexpected global publication during R3b")
        processed.append(item.index)
        transferred += result.downloaded
        reused += result.reused
        if report is not None:
            report(item.index, result, imported)
    return BatchResult(
        processed=tuple(processed),
        downloaded_objects=transferred,
        reused_objects=reused,
        newly_imported=len(processed),
        global_status=inspect_assembly(preflight.global_dir),
    )


def plan_and_preflight(
    fs: Any,
    start: str,
    end_exclusive: str,
    blocks_dir: str | Path,
    global_dir: str | Path,
    *,
    max_blocks: int = 1,
    max_total_gib: float = 2.0,
    max_block_gib: float = 2.0,
) -> BatchPreflight:
    source = load_source_profile(fs)
    period = plan_retrospective_range(source, start, end_exclusive)
    return prepare_retrospective_batch(
        fs, period, blocks_dir, global_dir,
        max_blocks=max_blocks,
        max_total_gib=max_total_gib,
        max_block_gib=max_block_gib,
    )
