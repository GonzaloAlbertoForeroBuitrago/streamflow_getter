"""R3c: explicitly bounded, resumable orchestration of R3b time-block batches.

A request may span the whole 1979--2023 archive, but each *invocation* is capped
by its own block count, compressed-source-byte budget and runtime. The runner
never publishes the final global Zarr, changes source encoding, or cleans locks.
Its durable checkpoints are R3b/R2b's per-block verified global receipts.

Plan-only execution reads pinned NOAA metadata, one pending block's S3 object
HEADs, and local manifest metadata. --execute is required for data transfers.
"""

from __future__ import annotations

import math
import shutil
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .batch import (
    BatchPreflight,
    execute_retrospective_batch,
    load_source_profile,
    prepare_retrospective_batch,
)
from .materialize import GLOBAL_NAME, AssemblyStatus, inspect_assembly
from .planner import RetrospectivePlan, plan_retrospective_range

_GIB = 1024**3
_MIB = 1024**2
_MAX_NEW_BLOCKS = 8
_MAX_TOTAL_GIB = 16.0
_MAX_RUNTIME_MINUTES = 240.0
_LOCK_NAME = ".nwm_retrospective_r3c_runner.lock"


@dataclass(frozen=True)
class RunnerLimits:
    """Per-invocation safety limits; deliberately no unbounded option."""

    max_new_blocks: int = 1
    max_total_gib: float = 2.0
    max_block_gib: float = 2.0
    max_runtime_minutes: float = 20.0
    min_free_gib: float = 2.0
    workers: int = 4


@dataclass(frozen=True)
class RunnerPreflight:
    period: RetrospectivePlan
    next_batch: BatchPreflight
    limits: RunnerLimits
    blocks_dir: Path
    global_dir: Path

    @property
    def next_block_index(self) -> int | None:
        if self.next_batch.selected:
            return self.next_batch.selected[0].index
        return None


@dataclass(frozen=True)
class RunnerResult:
    initial_global_blocks: int
    final_global_blocks: int
    required_global_blocks: int
    processed: tuple[int, ...]
    downloaded_objects: int
    reused_objects: int
    reserved_source_bytes: int
    stop_reason: str
    elapsed_seconds: float
    global_published: bool


def _number(name: str, value: object, *, maximum: float, minimum: float = 0.0) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (float, int))
        or not math.isfinite(value)
        or not minimum < value <= maximum
    ):
        raise ValueError(f"{name} must be a finite number >{minimum} and <={maximum}")


def validate_runner_limits(limits: RunnerLimits) -> None:
    if not isinstance(limits, RunnerLimits):
        raise TypeError("Expected RunnerLimits")
    if type(limits.max_new_blocks) is not int or not 1 <= limits.max_new_blocks <= _MAX_NEW_BLOCKS:
        raise ValueError(f"max_new_blocks must be an integer from 1 to {_MAX_NEW_BLOCKS}")
    if type(limits.workers) is not int or not 1 <= limits.workers <= 4:
        raise ValueError("workers must be an integer from 1 to 4")
    _number("max_total_gib", limits.max_total_gib, maximum=_MAX_TOTAL_GIB)
    _number("max_block_gib", limits.max_block_gib, maximum=8.0)
    _number("max_runtime_minutes", limits.max_runtime_minutes, maximum=_MAX_RUNTIME_MINUTES)
    _number("min_free_gib", limits.min_free_gib, maximum=1024.0)


def _no_lock(global_dir: Path) -> None:
    lock = global_dir / f".{GLOBAL_NAME}.lock"
    if lock.exists() or lock.is_symlink():
        raise RuntimeError(f"Global assembly lock needs manual review before downloads: {lock}")


def _select_next(
    fs: Any, period: RetrospectivePlan, blocks_dir: Path, global_dir: Path,
    limits: RunnerLimits,
) -> BatchPreflight:
    _no_lock(global_dir)
    return prepare_retrospective_batch(
        fs, period, blocks_dir, global_dir,
        max_blocks=1,
        max_total_gib=8.0,  # Only for one-block HEAD; cumulative budget checked separately.
        max_block_gib=limits.max_block_gib,
    )


def prepare_retrospective_run(
    fs: Any,
    start: str,
    end_exclusive: str,
    blocks_dir: str | Path,
    global_dir: str | Path,
    *,
    limits: RunnerLimits | None = None,
) -> RunnerPreflight:
    """Read-only preview of the next pending block in a requested UTC interval.

    Consistent global receipts are *not* rehashed during preview; they will be
    checked completely by R2b before final publication of the whole archive.
    """
    limits = limits if limits is not None else RunnerLimits()
    validate_runner_limits(limits)
    source = load_source_profile(fs)
    period = plan_retrospective_range(source, start, end_exclusive)
    blocks_dir, global_dir = Path(blocks_dir), Path(global_dir)
    next_batch = _select_next(fs, period, blocks_dir, global_dir, limits)
    return RunnerPreflight(period, next_batch, limits, blocks_dir, global_dir)


def _real_dir(path: Path) -> None:
    """Require destination/parent to be directories, not symlinks."""
    if path.is_symlink() or not path.is_dir():
        raise RuntimeError(f"Expected a real destination directory: {path}")
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise RuntimeError(f"Destination is not a real directory: {path}")


def _lock_runner(global_dir: Path) -> Path:
    """Exclusive top-level R3c lock; a stale lock is never auto-removed."""
    if global_dir.exists() or global_dir.is_symlink():
        _real_dir(global_dir)
    else:
        global_dir.mkdir(parents=True)
        _real_dir(global_dir)
    lock = global_dir / _LOCK_NAME
    try:
        lock.mkdir()
    except FileExistsError as error:
        raise RuntimeError(f"Active/stale retrospective runner lock: {lock}") from error
    return lock


def _nearest_real_directory(path: Path) -> Path:
    candidate = path
    while not candidate.exists() and not candidate.is_symlink():
        if candidate.parent == candidate:
            raise RuntimeError("No existing ancestor for filesystem check")
        candidate = candidate.parent
    _real_dir(candidate)
    return candidate


def _require_shared_filesystem(blocks_dir: Path, global_dir: Path) -> None:
    # Hard-link imports fail across devices; reject before any NOAA transfer.
    source_device = _nearest_real_directory(blocks_dir).stat().st_dev
    global_device = _nearest_real_directory(global_dir).stat().st_dev
    if source_device != global_device:
        raise RuntimeError("Native blocks and global staging must share one filesystem for hard links")


def _require_disk_space(blocks_dir: Path, source_bytes: int, min_free_gib: float) -> None:
    """Conservative pre-block headroom; independent of R3a's own disk check.

    Hard-linking avoids a second physical copy in global staging on one volume.
    Count an entire source block even if R3a might reuse local object receipts.
    """
    free = shutil.disk_usage(_nearest_real_directory(blocks_dir)).free
    required = int(min_free_gib * _GIB) + int(1.2 * source_bytes) + 256 * _MIB
    if free < required:
        raise RuntimeError(
            f"Insufficient disk headroom before download: {free / _GIB:.3f} GiB free, "
            f"{required / _GIB:.3f} GiB required (including reserve)"
        )


def execute_retrospective_run(
    fs: Any,
    preview: RunnerPreflight,
    *,
    report: Callable[[int, int, int, AssemblyStatus], None] | None = None,
) -> RunnerResult:
    """Explicitly download/import bounded blocks, then stop with a reason.

    The runtime cap is checked *between* complete blocks. A block already in
    progress is allowed to finish so that receipt-based recovery stays safe.
    Source bytes are charged conservatively even for source blocks later reused.
    No final-global publication occurs here, regardless of completion status.
    """
    limits = preview.limits
    validate_runner_limits(limits)
    if preview.period.source.metadata_sha256 != preview.next_batch.period.source.metadata_sha256:
        raise ValueError("Preview source profile mismatch")
    if preview.blocks_dir != preview.next_batch.blocks_dir or preview.global_dir != preview.next_batch.global_dir:
        raise ValueError("Preview output destinations differ")
    if not preview.period.blocks:
        raise ValueError("No retrospective blocks requested")
    started = time.monotonic()
    lock = _lock_runner(preview.global_dir)
    try:
        _no_lock(preview.global_dir)
        # Re-read pinned metadata *under* the runner lock, avoiding stale preview.
        current_source = load_source_profile(fs)
        if current_source != preview.period.source:
            raise RuntimeError("NOAA source profile changed since runner preflight")
        period = preview.period
        prior_global = inspect_assembly(preview.global_dir)
        initial_count = prior_global.completed_blocks
        processed: list[int] = []
        downloaded = reused = reserved = 0
        stop_reason = "UNDETERMINED"
        max_bytes = int(limits.max_total_gib * _GIB)

        while True:
            if len(processed) >= limits.max_new_blocks:
                stop_reason = "BLOCK_LIMIT"
                break
            if time.monotonic() - started >= limits.max_runtime_minutes * 60:
                stop_reason = "RUNTIME_LIMIT"
                break

            candidate = _select_next(
                fs, period, preview.blocks_dir, preview.global_dir, limits,
            )
            if not candidate.selected:
                stop_reason = "REQUESTED_RANGE_COMPLETE"
                break
            item = candidate.selected[0]
            # Reserve entire source bytes even if some/all local objects are reusable.
            if item.native.compressed_bytes > max_bytes - reserved:
                stop_reason = "SOURCE_BUDGET_LIMIT"
                break
            _require_shared_filesystem(preview.blocks_dir, preview.global_dir)
            _require_disk_space(preview.blocks_dir, item.native.compressed_bytes, limits.min_free_gib)

            result = execute_retrospective_batch(
                fs, candidate, workers=limits.workers,
            )
            if result.processed != (item.index,) or result.newly_imported != 1:
                raise RuntimeError("R3b did not import precisely the expected verified block")
            if result.global_status.published:
                raise RuntimeError("Unrequested global publication detected")
            if result.global_status.completed_blocks != candidate.global_status.completed_blocks + 1:
                raise RuntimeError("Global receipt inventory changed unexpectedly")
            processed.append(item.index)
            downloaded += result.downloaded_objects
            reused += result.reused_objects
            reserved += item.native.compressed_bytes
            if report is not None:
                report(item.index, len(processed), reserved, result.global_status)

        current = inspect_assembly(preview.global_dir)
        if current.published and not prior_global.published:
            raise RuntimeError("Global dataset was unexpectedly published by the runner")
        return RunnerResult(
            initial_global_blocks=initial_count,
            final_global_blocks=current.completed_blocks,
            required_global_blocks=current.required_blocks,
            processed=tuple(processed),
            downloaded_objects=downloaded,
            reused_objects=reused,
            reserved_source_bytes=reserved,
            stop_reason=stop_reason,
            elapsed_seconds=time.monotonic() - started,
            global_published=current.published,
        )
    finally:
        # Normal failure/exception: lock removed; SIGKILL/hard crash may leave it.
        # A stale lock is deliberately NOT deleted by any future invocation.
        lock.rmdir()
