"""Read-only inventory of the pinned NWM retrospective compressed chunks.

The inventory reads consolidated metadata and object listings, never chunk
payloads. It records compressed source bytes, not filesystem allocation or
network traffic. Recheck each block against the inventory before acquisition;
the listing is not an atomic snapshot of the remote archive.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .acquire import BlockDownloadPlan, SourceObject
from .batch import load_source_profile
from .planner import (
    HOURS_PER_BLOCK,
    REACHES_PER_CHUNK,
    SOURCE_HOURS,
    SOURCE_METADATA_SHA256,
    SOURCE_REACHES,
    SOURCE_ROOT,
    SourceProfile,
)

_MAX_OBJECT_BYTES = 64 * 1024**2
_ARRAYS = ("streamflow", "time", "feature_id")


def _check_source(source: SourceProfile) -> None:
    expected = SourceProfile(
        metadata_sha256=SOURCE_METADATA_SHA256,
        source_root=SOURCE_ROOT,
        total_hours=SOURCE_HOURS,
        reach_count=SOURCE_REACHES,
        hours_per_block=HOURS_PER_BLOCK,
        reaches_per_chunk=REACHES_PER_CHUNK,
        time_block_count=574,
        reach_chunk_count=93,
    )
    if not isinstance(source, SourceProfile) or source != expected:
        raise ValueError("Inventory requires the pinned NWM 3.0 source profile")


def _ordered_keys(source: SourceProfile) -> tuple[str, ...]:
    return (
        tuple(
            f"streamflow/{ti}.{ri}"
            for ti in range(source.time_block_count)
            for ri in range(source.reach_chunk_count)
        )
        + tuple(f"time/{ti}" for ti in range(source.time_block_count))
        + ("feature_id/0",)
    )


def _check_index(index: int, source: SourceProfile) -> None:
    if type(index) is not int or not 0 <= index < source.time_block_count:
        raise ValueError("time block index must be an integer from 0 to 573")


def _valid_size(size: Any) -> bool:
    return type(size) is int and 0 < size <= _MAX_OBJECT_BYTES


def _valid_etag(etag: Any) -> bool:
    return isinstance(etag, str) and bool(etag.strip())


@dataclass(frozen=True)
class ArchiveInventory:
    """Complete immutable object inventory, ordered by global Zarr chunk key.

    ``objects`` contains all streamflow chunks in time/reach order, followed
    by time chunks and feature_id/0. Its SourceObject.local_key values are
    GLOBAL keys; a native block remaps its time dimension to zero.
    """

    source: SourceProfile
    objects: tuple[SourceObject, ...]

    def __post_init__(self) -> None:
        _check_source(self.source)
        expected = _ordered_keys(self.source)
        if not isinstance(self.objects, tuple) or len(self.objects) != len(expected):
            raise ValueError(
                "Archive inventory must contain exactly 53957 chunk objects"
            )
        for key, item in zip(expected, self.objects):
            if (
                not isinstance(item, SourceObject)
                or item.source_key != f"{self.source.source_root}/{key}"
                or item.local_key != key
                or not _valid_size(item.size_bytes)
                or not _valid_etag(item.etag)
            ):
                raise ValueError(f"Invalid or out-of-order inventory object: {key}")

    @property
    def archive_bytes(self) -> int:
        """Compressed bytes of the unique chunks in the final global store."""
        return sum(item.size_bytes for item in self.objects)

    @property
    def repeated_block_bytes(self) -> int:
        """Compressed payload retained when every native block is kept.

        Flow and time hard links add no duplicate payload. Each native block
        has its own downloaded feature_id chunk, so include those copies.
        Metadata, receipts, filesystem allocation, and free-space reserves
        are deliberately outside this payload-only figure.
        """
        return (
            self.archive_bytes
            + (self.source.time_block_count - 1) * self.objects[-1].size_bytes
        )

    def objects_for_block(self, index: int) -> tuple[SourceObject, ...]:
        """Return one block's 95 source objects, with their global local keys."""
        _check_index(index, self.source)
        reaches = self.source.reach_chunk_count
        flow_count = self.source.time_block_count * reaches
        return self.objects[index * reaches : (index + 1) * reaches] + (
            self.objects[flow_count + index],
            self.objects[-1],
        )

    def block_bytes(self, index: int) -> int:
        """Full native block payload, including its feature coordinate copy."""
        return sum(item.size_bytes for item in self.objects_for_block(index))


def inspect_archive_inventory(fs: Any) -> ArchiveInventory:
    """List all required chunk objects without opening a chunk payload.

    ``fs`` is an anonymous S3-compatible filesystem providing info/open for
    the pinned .zmetadata and find(prefix, detail=True) for object listings.
    Missing, unexpected, duplicate, and malformed chunk entries fail closed.
    Only the exact .zarray/.zattrs names and a zero-byte array-root marker
    are ignored. Consolidated metadata is checked before/after the listings.
    """
    source = load_source_profile(fs)
    _check_source(source)
    ordered = _ordered_keys(source)
    expected = set(ordered)
    found: dict[str, SourceObject] = {}
    seen: set[str] = set()
    root = f"{source.source_root}/"

    for array in _ARRAYS:
        prefix = f"{root}{array}"
        listing = fs.find(prefix, detail=True)
        if not isinstance(listing, Mapping):
            raise TypeError("Source object listing must be a detailed mapping")
        for key, info in listing.items():
            if not isinstance(key, str) or not key.startswith(f"{prefix}/"):
                raise RuntimeError(
                    f"Object outside the requested source prefix: {key!r}"
                )
            if key in seen:
                raise RuntimeError(f"Duplicate source object listing: {key}")
            seen.add(key)
            if not isinstance(info, Mapping):
                raise TypeError(f"Malformed source object listing: {key}")
            if info.get("name", key) != key:
                raise RuntimeError(f"Source listing key/name mismatch: {key}")
            if key == f"{prefix}/":
                if (
                    type(info.get("size")) is not int
                    or info["size"] != 0
                    or info.get("type", "file") not in ("file", "directory")
                ):
                    raise RuntimeError(f"Invalid source array-root marker: {key}")
                continue
            if info.get("type", "file") != "file":
                raise RuntimeError(f"Expected a source object, not a directory: {key}")

            local = key[len(root) :]
            if local in (f"{array}/.zarray", f"{array}/.zattrs"):
                continue
            if local not in expected:
                raise RuntimeError(f"Unexpected source chunk key: {key}")
            size = info.get("size")
            etag = info.get("ETag", info.get("etag"))
            if not _valid_size(size):
                raise RuntimeError(f"Invalid compressed source object size: {key}")
            if not _valid_etag(etag):
                raise RuntimeError(f"Source S3 ETag missing or invalid: {key}")
            found[local] = SourceObject(key, local, size, etag)

    missing = expected.difference(found)
    if missing:
        examples = ", ".join(sorted(missing)[:5])
        raise RuntimeError(
            f"Incomplete source archive: {len(missing)} chunk objects missing ({examples})"
        )
    after = load_source_profile(fs)
    if after != source:
        raise RuntimeError("Source metadata changed during archive inventory")
    return ArchiveInventory(source, tuple(found[key] for key in ordered))


def validate_block_against_inventory(
    inventory: ArchiveInventory, plan: BlockDownloadPlan
) -> None:
    """Reject a changed or incompatible source block before payload transfer.

    A listing ETag is an object identity token, not a promised SHA-256. Native
    acquisition still performs its usual transfer and local hash validation.
    This check does not make the listing an atomic remote snapshot.
    """
    if not isinstance(inventory, ArchiveInventory) or not isinstance(
        plan, BlockDownloadPlan
    ):
        raise TypeError("Expected ArchiveInventory and BlockDownloadPlan instances")
    _check_index(plan.index, inventory.source)
    source = inventory.source
    expected_hours = min(
        source.hours_per_block,
        source.total_hours - plan.index * source.hours_per_block,
    )
    if (
        plan.source_profile != source
        or plan.source_metadata_sha256 != source.metadata_sha256
        or type(plan.hours) is not int
        or plan.hours != expected_hours
        or type(plan.source_metadata_bytes) is not int
        or not 0 < plan.source_metadata_bytes <= 1024**2
    ):
        raise RuntimeError("Source block metadata differs from archive inventory")

    expected_objects = inventory.objects_for_block(plan.index)
    if not isinstance(plan.objects, tuple) or len(plan.objects) != len(
        expected_objects
    ):
        raise RuntimeError(
            "Source block object coverage differs from archive inventory"
        )
    for position, (expected, actual) in enumerate(zip(expected_objects, plan.objects)):
        if position < source.reach_chunk_count:
            local = f"streamflow/0.{position}"
        elif position == source.reach_chunk_count:
            local = "time/0"
        else:
            local = "feature_id/0"
        if (
            not isinstance(actual, SourceObject)
            or actual.source_key != expected.source_key
            or actual.local_key != local
            or not _valid_size(actual.size_bytes)
            or actual.size_bytes != expected.size_bytes
            or actual.etag != expected.etag
        ):
            raise RuntimeError(
                f"Source object changed since archive inventory: {expected.source_key}"
            )
