"""Bounded no-DA source inventory and generation-pinned native staging.

Inventory performs HEAD requests only. Staging publishes one native file and
its transport receipt without modifying either the retrospective or a Zarr
store. Local audits remain explicitly unbound: HTTP provenance belongs to the
generation-checked transport manifest, not caller-supplied audit arguments.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass, replace
from datetime import timedelta
from pathlib import Path
from urllib.request import Request

from streamflow_getter import nwm_bulk
from streamflow_getter.nwm_bulk import NativeBulkReceipt
from streamflow_getter.operational_nwm import ForecastConfig
from streamflow_getter.operational_versions import forecast_initialization_utc

from .continuation_audit import (
    NoDASourceAudit,
    _feature_ids,
    audit_no_da_source,
)
from .continuation_plan import (
    NoDAContinuationSegment,
    NoDAHourSource,
    iter_no_da_sources,
    plan_no_da_continuation,
)

MAX_INVENTORY_HOURS = 24
MAX_NATIVE_SOURCE_BYTES = 128 * 1024**2
_KIND = "nwm_native_no_da_analysis_t0"
_BINDING = "gcs_generation_response_verified"
_GENERATION = re.compile(r"[1-9][0-9]*\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class NoDASourceSnapshot:
    """An expected source identity and its observed GCS response metadata."""

    source: NoDAHourSource
    generation: str
    size_bytes: int
    etag: str

    @property
    def pinned_url(self) -> str:
        return f"{self.source.native_url}?generation={self.generation}"


@dataclass(frozen=True)
class NoDAStagedSource:
    """A native source with transport receipt and an offline scientific audit.

    Consumers must call ``verify_staged_no_da_source`` before reading values.
    Merely constructing this dataclass does not establish verified provenance.
    """

    config: ForecastConfig
    receipt: NativeBulkReceipt
    audit: NoDASourceAudit


def _timeout(value: float) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError("timeout_seconds must be finite and positive")


def _source_for_config(config: ForecastConfig) -> NoDAHourSource:
    if not isinstance(config, ForecastConfig):
        raise TypeError("config must be a ForecastConfig")
    if config.product != "analysis_assim_no_da":
        raise ValueError("Only analysis_assim_no_da tm00 sources are supported")
    start = forecast_initialization_utc(config)
    segment = plan_no_da_continuation(
        start.isoformat(), (start + timedelta(hours=1)).isoformat(), max_segments=1
    ).segments[0]
    return next(iter_no_da_sources(segment))


def _validate_snapshot(snapshot: NoDASourceSnapshot) -> None:
    if not isinstance(snapshot, NoDASourceSnapshot):
        raise TypeError("snapshot must be a NoDASourceSnapshot")
    source = snapshot.source
    if not isinstance(source, NoDAHourSource):
        raise TypeError("snapshot.source must be a NoDAHourSource")
    if source != _source_for_config(source.config) or type(source.lead_hour) is not int:
        raise ValueError("Snapshot source differs from its canonical no-DA identity")
    if not isinstance(snapshot.generation, str) or not _GENERATION.fullmatch(
        snapshot.generation
    ):
        raise ValueError("Snapshot requires a positive decimal GCS generation")
    if (
        type(snapshot.size_bytes) is not int
        or not 0 < snapshot.size_bytes <= MAX_NATIVE_SOURCE_BYTES
    ):
        raise ValueError("Native source size must be positive and at most 128 MiB")
    if (
        not isinstance(snapshot.etag, str)
        or not snapshot.etag.strip()
        or "\r" in snapshot.etag
        or "\n" in snapshot.etag
    ):
        raise ValueError("Snapshot requires a nonempty ETag")


def _head_source(source: NoDAHourSource, timeout_seconds: float) -> NoDASourceSnapshot:
    request = Request(
        source.native_url,
        headers={
            "User-Agent": "streamflow-getter-no-da-inventory",
            "Accept-Encoding": "identity",
        },
        method="HEAD",
    )
    with nwm_bulk.urlopen(request, timeout=timeout_seconds) as response:
        size, metadata = nwm_bulk._checked_response_metadata(
            response,
            request_url=source.native_url,
            expected_generation=None,
            expected_size_bytes=None,
            expected_etag=None,
        )
        if response.geturl() != source.native_url:
            raise ValueError("HEAD response URL differs from requested no-DA source")
        snapshot = NoDASourceSnapshot(
            source, metadata["generation"], size, metadata["etag"]
        )
        _validate_snapshot(snapshot)
        return snapshot


def inspect_no_da_sources(
    segment: NoDAContinuationSegment, *, timeout_seconds: float = 60.0
) -> tuple[NoDASourceSnapshot, ...]:
    """HEAD at most 24 canonical hourly sources, with no payload reads or writes.

    The entire segment is validated before the first request. Missing objects
    and invalid responses fail the inventory; no forecast or assimilated
    substitute is selected. Object sizes are limited to 128 MiB in this pilot.
    """
    _timeout(timeout_seconds)
    if not isinstance(segment, NoDAContinuationSegment):
        raise TypeError("segment must be a NoDAContinuationSegment")
    if (
        type(segment.logical_hours) is not int
        or not 1 <= segment.logical_hours <= MAX_INVENTORY_HOURS
    ):
        raise ValueError("Pilot source inventory is limited to 1..24 hours per segment")
    sources = tuple(iter_no_da_sources(segment))
    return tuple(_head_source(source, timeout_seconds) for source in sources)


def _source_record(source: NoDAHourSource) -> dict:
    record = asdict(source)
    record["valid_time_utc"] = source.valid_time_utc.isoformat()
    return record


def _snapshot_record(snapshot: NoDASourceSnapshot) -> dict:
    return {
        "generation": snapshot.generation,
        "size_bytes": snapshot.size_bytes,
        "etag": snapshot.etag,
        "pinned_url": snapshot.pinned_url,
    }


def _audit_record(audit: NoDASourceAudit) -> dict:
    record = json.loads(json.dumps(asdict(audit)))
    # Temporary and published paths differ; the local hash assertion does not
    # change the source scientific contract or prove remote provenance.
    record.pop("path")
    record.pop("expected_sha256_supplied")
    return record


def _require_ready(audit: NoDASourceAudit) -> None:
    if not audit.encoding_matches_reference:
        raise ValueError("Native no-DA encoding does not match the retrospective")
    if audit.feature_alignment.missing_reference_ids:
        raise ValueError("Native no-DA source is missing reference feature IDs")
    if not audit.coverage_ready_for_projection:
        raise ValueError("Native no-DA source is not ready for reference projection")


def _source_location(value: str | Path) -> Path:
    destination = Path(value).expanduser()
    if any(part.is_symlink() for part in (destination, *destination.parents)):
        raise ValueError("Native no-DA destination must not traverse symlinks")
    return destination


def _read_record(path: Path, manifest: Path) -> dict | None:
    _source_location(path.parent)
    if path.parent.is_symlink() or path.is_symlink() or manifest.is_symlink():
        raise FileExistsError(
            "Refusing symlinked no-DA source, manifest or destination"
        )
    if not path.exists() and not manifest.exists():
        return None
    if not path.is_file() or not manifest.is_file():
        raise FileExistsError(
            "Incomplete no-DA file/manifest pair; manual review required"
        )
    if manifest.stat().st_size > 1024**2:
        raise FileExistsError("Oversized native no-DA manifest")
    try:
        record = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise FileExistsError("Cannot read native no-DA manifest") from error
    if not isinstance(record, dict):
        raise FileExistsError("Native no-DA manifest must be a JSON object")
    return record


def _bound_receipt(snapshot, path, manifest, *, expected_sha256=None):
    record = _read_record(path, manifest)
    if record is None:
        return None, None
    if (
        type(record.get("schema")) is not int
        or record["schema"] != 1
        or record.get("status") != "VERIFIED"
        or record.get("kind") != _KIND
        or record.get("transport_binding") != _BINDING
        or record.get("source") != _source_record(snapshot.source)
        or record.get("source_snapshot") != _snapshot_record(snapshot)
    ):
        raise FileExistsError(
            "Native no-DA manifest source identity or schema mismatch"
        )
    digest = record.get("sha256")
    if (
        type(record.get("size_bytes")) is not int
        or record["size_bytes"] != snapshot.size_bytes
        or record.get("generation") != snapshot.generation
        or record.get("etag") != snapshot.etag
        or not isinstance(digest, str)
        or not _SHA256.fullmatch(digest)
    ):
        raise FileExistsError("Native no-DA receipt differs from source snapshot")
    if (
        path.stat().st_size != snapshot.size_bytes
        or nwm_bulk._sha256_file(path) != digest
        or (expected_sha256 is not None and digest != expected_sha256)
    ):
        raise FileExistsError("Native no-DA local file failed size or SHA-256 check")
    receipt = NativeBulkReceipt(
        "reused_local_only",
        path,
        manifest,
        snapshot.size_bytes,
        digest,
        snapshot.generation,
        snapshot.etag,
    )
    return receipt, record


def _fresh_audit(snapshot, receipt, reference, record):
    audit = audit_no_da_source(
        receipt.path,
        snapshot.source.config,
        reference,
        expected_sha256=receipt.sha256,
        source_url=snapshot.pinned_url,
        generation=snapshot.generation,
    )
    _require_ready(audit)
    if record.get("contract") != _audit_record(audit):
        raise FileExistsError(
            "Native no-DA manifest scientific audit differs from local source"
        )
    return audit


def stage_no_da_source(
    snapshot: NoDASourceSnapshot,
    destination_dir: str | Path,
    reference_feature_ids,
    *,
    timeout_seconds: float = 60.0,
) -> NoDAStagedSource:
    """GET one pinned source, audit it and publish without overwriting files.

    Reuse is fully local and requires the exact URL, generation, size, ETag,
    source hash and scientific audit previously recorded. It does not check
    whether a newer generation exists. Filename dates are omitted by NOAA;
    callers must partition destinations by date/cycle to avoid collisions.
    """
    _timeout(timeout_seconds)
    _validate_snapshot(snapshot)
    reference = _feature_ids(reference_feature_ids, "reference_feature_ids")
    destination = _source_location(destination_dir)
    path = destination / snapshot.source.filename
    manifest = destination / f"{snapshot.source.filename}.manifest.json"
    receipt, record = _bound_receipt(snapshot, path, manifest)
    if receipt is None:
        destination.mkdir(parents=True, exist_ok=True)

        def validate(candidate):
            audit = audit_no_da_source(
                candidate,
                snapshot.source.config,
                reference,
                source_url=snapshot.pinned_url,
                generation=snapshot.generation,
            )
            _require_ready(audit)
            return _audit_record(audit)

        receipt = nwm_bulk._stage_native_file(
            path,
            manifest,
            request_url=snapshot.pinned_url,
            source_record=_source_record(snapshot.source),
            validate_source=validate,
            timeout_seconds=timeout_seconds,
            expected_generation=snapshot.generation,
            expected_size_bytes=snapshot.size_bytes,
            expected_etag=snapshot.etag,
            manifest_metadata={
                "kind": _KIND,
                "transport_binding": _BINDING,
                "source_snapshot": _snapshot_record(snapshot),
            },
        )
        _, record = _bound_receipt(
            snapshot, path, manifest, expected_sha256=receipt.sha256
        )
    audit = _fresh_audit(snapshot, receipt, reference, record)
    return NoDAStagedSource(snapshot.source.config, receipt, audit)


def verify_staged_no_da_source(
    staged: NoDAStagedSource, reference_feature_ids
) -> NoDAStagedSource:
    """Recheck a transport receipt and current local bytes without any network.

    This prevents trusting an arbitrary in-memory dataclass as a receipt. The
    manifest must be produced by the native no-DA staging protocol, and its
    scientific audit must match a new audit of the local file. As with the
    existing download receipts, this is an integrity check in a trusted local
    workspace, not a digital signature against hostile manifest fabrication.
    """
    if not isinstance(staged, NoDAStagedSource):
        raise TypeError("staged must be a NoDAStagedSource")
    if not isinstance(staged.receipt, NativeBulkReceipt) or not isinstance(
        staged.audit, NoDASourceAudit
    ):
        raise TypeError("Staged source requires a native receipt and a no-DA audit")
    receipt = staged.receipt
    snapshot = NoDASourceSnapshot(
        _source_for_config(staged.config),
        receipt.generation,
        receipt.size_bytes,
        receipt.etag,
    )
    _validate_snapshot(snapshot)
    path, manifest = Path(receipt.path), Path(receipt.manifest_path)
    if (
        path.name != snapshot.source.filename
        or manifest != path.parent / f"{path.name}.manifest.json"
        or receipt.disposition not in {"published", "reused_local_only"}
    ):
        raise ValueError("Staged no-DA receipt has invalid source paths or disposition")
    verified, record = _bound_receipt(
        snapshot, path, manifest, expected_sha256=receipt.sha256
    )
    if (
        verified is None
        or replace(verified, disposition=receipt.disposition) != receipt
    ):
        raise ValueError(
            "Staged no-DA receipt does not match a verified local manifest"
        )
    reference = _feature_ids(reference_feature_ids, "reference_feature_ids")
    audit = _fresh_audit(snapshot, receipt, reference, record)
    if audit != staged.audit:
        raise ValueError("Staged no-DA audit differs from a fresh local audit")
    return NoDAStagedSource(staged.config, receipt, audit)
