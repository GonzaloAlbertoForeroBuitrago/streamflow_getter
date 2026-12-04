"""Inventory-gated acquisition of the complete NWM 3.0 retrospective archive.

Preserves R3a transfers and R2b hard-link assembly. One shared runner lock spans
the run; R3b still acquires exactly one bounded block at a time. Runtime and
payload budgets apply to this invocation. Global receipts are the authoritative
resume checkpoints; the per-run journal is an audit trail, not a completion flag.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import runner as bounded
from .batch import (
    _verified_global_receipt_presence,
    execute_retrospective_batch,
    load_source_profile,
    prepare_retrospective_batch,
)
from .inventory import (
    ArchiveInventory,
    inspect_archive_inventory,
    validate_block_against_inventory,
)
from .materialize import (
    AssemblyStatus,
    finalize_full_retrospective,
    inspect_assembly,
    verify_imported_blocks,
)
from .planner import FIRST_UTC, RetrospectivePlan, plan_retrospective_range

_GIB = 1024**3
_MIB = 1024**2
_JOURNAL_DIR = "_archive_runs"
STOP_FILENAME = "STOP_RETROSPECTIVE"


@dataclass(frozen=True)
class ArchiveLimits:
    """Explicit full-archive resource limits; source bytes exclude wire overhead."""

    max_source_gib: float = 450.0
    min_free_gib: float = 50.0
    max_runtime_hours: float = 24.0
    workers: int = 4


@dataclass(frozen=True)
class ArchivePreflight:
    inventory: ArchiveInventory
    period: RetrospectivePlan
    limits: ArchiveLimits
    blocks_dir: Path
    global_dir: Path
    imported: tuple[int, ...]
    pending: tuple[int, ...]
    remaining_source_bytes: int
    free_bytes: int
    required_free_bytes: int
    status: AssemblyStatus

    @property
    def capacity_ok(self) -> bool:
        return self.free_bytes >= self.required_free_bytes

    @property
    def budget_ok(self) -> bool:
        return self.remaining_source_bytes <= int(self.limits.max_source_gib * _GIB)


@dataclass(frozen=True)
class ArchiveResult:
    processed: tuple[int, ...]
    downloaded_objects: int
    reused_objects: int
    reserved_source_bytes: int
    stop_reason: str
    elapsed_seconds: float
    status: AssemblyStatus
    journal_path: Path


def validate_archive_limits(limits: ArchiveLimits) -> None:
    if not isinstance(limits, ArchiveLimits):
        raise TypeError("Expected ArchiveLimits")
    for name, value, maximum in (
        ("max_source_gib", limits.max_source_gib, 4096.0),
        ("min_free_gib", limits.min_free_gib, 4096.0),
        ("max_runtime_hours", limits.max_runtime_hours, 168.0),
    ):
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not 0 < value <= maximum
        ):
            raise ValueError(f"{name} must be finite, >0 and <={maximum}")
    if type(limits.workers) is not int or not 1 <= limits.workers <= 4:
        raise ValueError("workers must be an integer from 1 to 4")


def inventory_document(inventory: ArchiveInventory) -> dict[str, Any]:
    """Serializable listing evidence. ETags are identities, not SHA-256 hashes."""
    return {
        "schema": "nwm-retrospective-source-inventory-v1",
        "source_root": inventory.source.source_root,
        "source_metadata_sha256": inventory.source.metadata_sha256,
        "unique_chunk_bytes": inventory.archive_bytes,
        "native_block_layout_bytes": inventory.repeated_block_bytes,
        "objects": [
            {"key": x.local_key, "bytes": x.size_bytes, "etag": x.etag}
            for x in inventory.objects
        ],
    }


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _full_period(inventory: ArchiveInventory) -> RetrospectivePlan:
    end = FIRST_UTC + timedelta(hours=inventory.source.total_hours)
    return plan_retrospective_range(
        inventory.source, FIRST_UTC.isoformat(), end.isoformat()
    )


def _local_preflight(
    inventory: ArchiveInventory,
    blocks_dir: Path,
    global_dir: Path,
    limits: ArchiveLimits,
) -> ArchivePreflight:
    period = _full_period(inventory)
    bounded._no_lock(global_dir)
    bounded._require_shared_filesystem(blocks_dir, global_dir)
    status = inspect_assembly(global_dir)
    if status.published:
        imported = tuple(block.index for block in period.blocks)
    else:
        imported = tuple(
            block.index
            for block in period.blocks
            if _verified_global_receipt_presence(global_dir, block.index, block.hours)
        )
    if len(imported) != status.completed_blocks:
        raise RuntimeError(
            "Global receipt count differs from the requested archive inventory"
        )
    imported_set = set(imported)
    pending = tuple(
        block.index for block in period.blocks if block.index not in imported_set
    )
    remaining = sum(inventory.block_bytes(index) for index in pending)
    largest = max((inventory.block_bytes(index) for index in pending), default=0)
    # Entire source blocks conservatively count even when some bytes are local.
    # Flow/time chunks are hard links; feature_id is acquired in each native block.
    # Add temporary-block and small-file allowance beyond the retained payload.
    overhead = math.ceil(0.2 * largest) + 256 * _MIB + _GIB if pending else 0
    required = remaining + overhead + math.ceil(limits.min_free_gib * _GIB)
    free = shutil.disk_usage(bounded._nearest_real_directory(blocks_dir)).free
    return ArchivePreflight(
        inventory,
        period,
        limits,
        blocks_dir,
        global_dir,
        imported,
        pending,
        remaining,
        free,
        required,
        status,
    )


def prepare_retrospective_archive(
    fs: Any,
    blocks_dir: str | Path,
    global_dir: str | Path,
    *,
    limits: ArchiveLimits | None = None,
) -> ArchivePreflight:
    """Read the entire source listing and local receipt metadata; write nothing.

    Local receipts are not rehashed here. Execution verifies every previously
    imported block before the first new payload transfer. Existing partial/native
    stores are conservatively charged in full until their bytes are revalidated.
    """
    controls = limits if limits is not None else ArchiveLimits()
    validate_archive_limits(controls)
    inventory = inspect_archive_inventory(fs)
    return _local_preflight(inventory, Path(blocks_dir), Path(global_dir), controls)


class _InventorySource:
    """Check fresh source size/ETag against the listing on every object open/HEAD."""

    def __init__(self, fs: Any, inventory: ArchiveInventory):
        self.fs = fs
        self.expected = {item.source_key: item for item in inventory.objects}

    def invalidate_cache(self, path: str) -> None:
        invalidate = getattr(self.fs, "invalidate_cache", None)
        if invalidate is not None:
            invalidate(path)

    def info(self, path: str) -> dict[str, Any]:
        self.invalidate_cache(path)
        actual = self.fs.info(path)
        expected = self.expected.get(path)
        if expected is not None and (
            actual.get("size") != expected.size_bytes
            or str(actual.get("ETag", actual.get("etag", ""))) != expected.etag
        ):
            raise RuntimeError(f"Source changed since archive inventory: {path}")
        return actual

    def open(self, path: str, mode: str = "rb"):
        if mode != "rb":
            raise ValueError("Archive source adapter is read-only")
        if path in self.expected:
            self.info(path)
        return self.fs.open(path, mode)


def _create_run_files(preview: ArchivePreflight) -> Path:
    parent = preview.global_dir / _JOURNAL_DIR
    if not parent.exists() and not parent.is_symlink():
        parent.mkdir()
    bounded._real_dir(parent)
    name = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:12]
    run_dir = parent / name
    run_dir.mkdir()
    document = _json_bytes(inventory_document(preview.inventory))
    with (run_dir / "source_inventory.json").open("xb") as stream:
        stream.write(document)
        stream.flush()
        os.fsync(stream.fileno())
    journal = run_dir / "events.jsonl"
    _event(
        journal,
        "RUN_START",
        {
            "inventory_sha256": hashlib.sha256(document).hexdigest(),
            "initial_imported": preview.imported,
            "remaining_source_bytes": preview.remaining_source_bytes,
            "max_source_gib": preview.limits.max_source_gib,
            "min_free_gib": preview.limits.min_free_gib,
            "max_runtime_hours": preview.limits.max_runtime_hours,
            "workers": preview.limits.workers,
        },
    )
    return journal


def _event(path: Path, event: str, details: dict[str, Any]) -> None:
    record = {"utc": datetime.now(UTC).isoformat(), "event": event, **details}
    with path.open("ab") as handle:
        handle.write(_json_bytes(record))
        handle.flush()
        os.fsync(handle.fileno())


def execute_retrospective_archive(
    fs: Any,
    preview: ArchivePreflight,
    *,
    finalize: bool = False,
    report: Callable[[dict[str, Any]], None] | None = None,
) -> ArchiveResult:
    """Acquire the full planned archive, resuming existing verified checkpoints.

    No payload is read if full remaining capacity or source budget is insufficient.
    Time and STOP_RETROSPECTIVE are checked between blocks. Failures stop the run;
    no outer retry loop hides them. Final publication occurs only with finalize=True
    after all blocks are present and the materializer's full SHA-256 scan succeeds.
    """
    validate_archive_limits(preview.limits)
    if type(finalize) is not bool:
        raise TypeError("finalize must be a bool")
    if preview.period != _full_period(preview.inventory):
        raise ValueError("Archive preview must cover the complete pinned retrospective")
    started = time.monotonic()
    journal: Path | None = None
    lock = bounded._lock_runner(preview.global_dir)
    processed: list[int] = []
    reserved = downloaded = reused = 0
    try:
        current = _local_preflight(
            preview.inventory,
            preview.blocks_dir,
            preview.global_dir,
            preview.limits,
        )
        if not current.capacity_ok:
            raise RuntimeError(
                f"Full remaining archive needs {current.required_free_bytes / _GIB:.3f} GiB "
                f"including reserve; only {current.free_bytes / _GIB:.3f} GiB is free"
            )
        if not current.budget_ok:
            raise RuntimeError(
                "Full remaining archive exceeds max_source_gib; no payload transfer started"
            )
        if (current.global_dir / STOP_FILENAME).exists():
            raise RuntimeError(
                f"Stop file exists: {current.global_dir / STOP_FILENAME}"
            )
        source = _InventorySource(fs, current.inventory)
        if load_source_profile(source) != current.inventory.source:
            raise RuntimeError("Source profile changed after inventory")
        journal = _create_run_files(current)
        if report is not None:
            report({"event": "VERIFY_EXISTING", "blocks": len(current.imported)})
        verified = verify_imported_blocks(current.global_dir)
        if verified != current.imported:
            raise RuntimeError(
                "Verified global block identities changed after preflight"
            )
        _event(journal, "EXISTING_BLOCKS_VERIFIED", {"indices": verified})
        expected_imported = set(verified)
        stop_reason = (
            "ARCHIVE_ALREADY_PUBLISHED" if current.status.published else "UNDETERMINED"
        )

        for index in current.pending:
            if time.monotonic() - started >= current.limits.max_runtime_hours * 3600:
                stop_reason = "RUNTIME_LIMIT"
                break
            if (current.global_dir / STOP_FILENAME).exists():
                stop_reason = "STOP_FILE"
                break
            candidate = prepare_retrospective_batch(
                source,
                current.period,
                current.blocks_dir,
                current.global_dir,
                max_blocks=1,
                max_total_gib=8.0,
                max_block_gib=8.0,
            )
            if (
                len(candidate.selected) != 1
                or candidate.selected[0].index != index
                or set(candidate.existing_imported) != expected_imported
                or candidate.global_status.published
            ):
                raise RuntimeError(
                    "Unexpected change to global block checkpoints; replan"
                )
            item = candidate.selected[0]
            validate_block_against_inventory(current.inventory, item.native)
            size = item.native.compressed_bytes
            if reserved + size > int(current.limits.max_source_gib * _GIB):
                stop_reason = "SOURCE_BUDGET_LIMIT"
                break
            bounded._require_shared_filesystem(current.blocks_dir, current.global_dir)
            bounded._require_disk_space(
                current.blocks_dir, size, current.limits.min_free_gib
            )
            _event(
                journal, "BLOCK_START", {"index": index, "reserved_source_bytes": size}
            )
            result = execute_retrospective_batch(
                source, candidate, workers=current.limits.workers
            )
            if (
                result.processed != (index,)
                or result.newly_imported != 1
                or result.global_status.completed_blocks != len(expected_imported) + 1
                or result.global_status.published
            ):
                raise RuntimeError(
                    "Block acquisition did not produce the expected global checkpoint"
                )
            expected_imported.add(index)
            processed.append(index)
            reserved += size
            downloaded += result.downloaded_objects
            reused += result.reused_objects
            progress = {
                "index": index,
                "completed_blocks": len(expected_imported),
                "required_blocks": len(current.period.blocks),
                "reserved_source_bytes": reserved,
                "downloaded_objects": downloaded,
                "reused_objects": reused,
                "elapsed_seconds": time.monotonic() - started,
            }
            _event(journal, "BLOCK_IMPORTED", progress)
            if report is not None:
                report({"event": "BLOCK_IMPORTED", **progress})
        else:
            if not current.status.published:
                stop_reason = "ALL_BLOCKS_ASSEMBLED"

        status = inspect_assembly(current.global_dir)
        if status.completed_blocks != len(expected_imported):
            raise RuntimeError("Global checkpoint count changed outside this run")
        if (
            finalize
            and not status.published
            and status.completed_blocks == status.required_blocks
        ):
            # Honour operator/runtime stop before an optional long final hash scan.
            if (current.global_dir / STOP_FILENAME).exists():
                stop_reason = "STOP_FILE"
            elif time.monotonic() - started >= current.limits.max_runtime_hours * 3600:
                stop_reason = "RUNTIME_LIMIT"
            else:
                _event(journal, "FINAL_VERIFICATION_START", {})
                if report is not None:
                    report(
                        {
                            "event": "FINAL_VERIFICATION_START",
                            "blocks": status.completed_blocks,
                        }
                    )
                status = finalize_full_retrospective(current.global_dir)
                if (
                    not status.published
                    or status.completed_blocks != status.required_blocks
                ):
                    raise RuntimeError(
                        "Final publication did not produce the complete archive"
                    )
                stop_reason = "ARCHIVE_PUBLISHED"
        elapsed = time.monotonic() - started
        _event(
            journal,
            "RUN_STOP",
            {
                "stop_reason": stop_reason,
                "processed": processed,
                "reserved_source_bytes": reserved,
                "elapsed_seconds": elapsed,
                "completed_blocks": status.completed_blocks,
                "published": status.published,
            },
        )
        return ArchiveResult(
            tuple(processed),
            downloaded,
            reused,
            reserved,
            stop_reason,
            elapsed,
            status,
            journal,
        )
    except (Exception, KeyboardInterrupt) as error:
        if journal is not None:
            _event(
                journal,
                "RUN_INTERRUPTED"
                if isinstance(error, KeyboardInterrupt)
                else "RUN_ERROR",
                {
                    "error_type": type(error).__name__,
                    "message": str(error),
                    "processed": processed,
                },
            )
        raise
    finally:
        # SIGKILL/power loss may leave this lock. Never remove another run's lock.
        lock.rmdir()
