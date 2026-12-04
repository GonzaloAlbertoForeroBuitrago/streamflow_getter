"""Conservative read-only discovery of R1b-compatible published block stores.

A manifest can match without proving every chunk still hashes correctly.
Never equate MANIFEST_MATCH_UNVERIFIED with scientific/byte verification.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .planner import (
    ORDERED_FEATURE_ID_SHA256,
    NativeTimeBlock,
    RetrospectivePlan,
    parse_utc_hour,
)


@dataclass(frozen=True)
class CatalogEntry:
    block_index: int
    path: Path
    status: str
    reason: str


def inspect_local_block(block: NativeTimeBlock, plan: RetrospectivePlan, output_dir: Path) -> CatalogEntry:
    """Inspect directory/manifest only. No network, checksum scans, or writes."""
    output = Path(output_dir)
    name = block.store_name
    target = output / name
    partial = output / f".{name.removesuffix('.zarr')}.partial"
    lock = output / f".{name.removesuffix('.zarr')}.lock"

    def result(status: str, reason: str) -> CatalogEntry:
        return CatalogEntry(block.index, target, status, reason)

    if partial.exists() or partial.is_symlink() or lock.exists() or lock.is_symlink():
        return result("REVIEW_REQUIRED", "Incomplete staging directory or lock is present")
    if not target.exists() and not target.is_symlink():
        return result("NOT_DOWNLOADED", "No published store present")
    if target.is_symlink() or not target.is_dir():
        return result("REVIEW_REQUIRED", "Published store is a symlink or not a directory")
    manifest_path = target / "_source_manifest.json"
    zmeta_path = target / ".zmetadata"
    if (
        manifest_path.is_symlink()
        or zmeta_path.is_symlink()
        or not manifest_path.is_file()
        or not zmeta_path.is_file()
    ):
        return result("REVIEW_REQUIRED", "Missing or linked manifest/Zarr metadata")
    try:
        if manifest_path.stat().st_size > 2 * 1024 * 1024:
            raise ValueError("Oversized manifest")
        with manifest_path.open("r", encoding="utf-8") as stream:
            record = json.load(stream)
        if not isinstance(record, dict):
            raise ValueError("Unexpected manifest type")
        objects = record.get("objects")
        if not isinstance(objects, dict):
            raise ValueError("Missing object manifest")
        object_names = {f"streamflow/0.{ri}" for ri in range(plan.source.reach_chunk_count)}
        object_names.update(("time/0", "feature_id/0"))
        if set(objects) != object_names:
            raise ValueError("Unexpected published source object inventory")
        if (
            record.get("status") != "complete"
            or record.get("source_root") != f"s3://{plan.source.source_root}"
            or record.get("source_consolidated_metadata_sha256") != plan.source.metadata_sha256
            or record.get("source_chunk_time_index") != block.index
            or record.get("source_chunk_time_shape") != block.hours
            or record.get("source_reach_shape") != plan.source.reach_count
            or record.get("ordered_feature_id_sha256") != ORDERED_FEATURE_ID_SHA256
            or sorted(record.get("variables", [])) != ["feature_id", "streamflow", "time"]
            or parse_utc_hour(record["first_utc"]) != block.first_utc
            or parse_utc_hour(record["last_utc"]) != block.last_utc
        ):
            raise ValueError("Source/time/network manifest mismatch")
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
        return result("REVIEW_REQUIRED", f"Manifest requires inspection: {error}")
    return result("MANIFEST_MATCH_UNVERIFIED", "Metadata consistent; chunk SHA-256 not rechecked")


def inspect_local_catalog(plan: RetrospectivePlan, output_dir: str | Path) -> tuple[CatalogEntry, ...]:
    """Classify every planned block without modifying any files."""
    return tuple(inspect_local_block(block, plan, Path(output_dir)) for block in plan.blocks)
