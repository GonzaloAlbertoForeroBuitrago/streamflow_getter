"""NWM bulk acquisition, first production increment (G4a).

Plan source identities using existing operational NWM conventions, and stage a
single complete native NetCDF source with bounded HTTP memory, exact content
hash, strict source metadata checks, and no-clobber publication.

This module intentionally does not yet implement multi-lead ingest, Zarr
storage or reach queries; those belong to subsequent G4/G5 increments.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from collections.abc import Callable
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any
from urllib.request import Request, urlopen

import numpy as np

from streamflow_getter.nwm_bulk_contract import inspect_native_channel_dataset
from streamflow_getter.operational_nwm import ForecastConfig, resolve_operational_source
from streamflow_getter.operational_versions import resolve_operational_nwm_version

_BLOCK_SIZE = 1 << 20
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class NativeBulkSource:
    """Validated remote-source identity for one operational forecast lead."""

    forecast_date: str
    forecast_cycle: int
    product: str
    domain: str
    lead_hour: int
    filename: str
    native_url: str
    expected_nwm_version: str


@dataclass(frozen=True)
class NativeBulkReceipt:
    """Content-verified local result; reuse does NOT recheck remote freshness."""

    disposition: str
    path: Path
    manifest_path: Path
    size_bytes: int
    sha256: str
    generation: str
    etag: str


def plan_native_bulk_leads(
    config: ForecastConfig,
    *,
    start_hour: int = 1,
    end_hour: int = 1,
) -> tuple[NativeBulkSource, ...]:
    """Plan one or more forecast leads without network access or data reads.

    Analysis t0 is intentionally excluded: it has a distinct time/source model.
    """
    if not isinstance(config, ForecastConfig):
        raise TypeError("config must be a ForecastConfig")
    if config.spec.analysis_only:
        raise ValueError("G4a supports forecast leads, not analysis t0")
    version = resolve_operational_nwm_version(config)
    if version is None:
        raise ValueError("NWM version is not in the verified operational registry")
    leads = config.forecast_hours(start_hour, end_hour)
    results = []
    for hour in leads:
        source = resolve_operational_source(config, hour)
        if source["source_product"] != config.product or source["lead_hour"] != hour:
            raise ValueError("Resolved source identity disagrees with the request")
        results.append(
            NativeBulkSource(
                forecast_date=config.date,
                forecast_cycle=config.cycle,
                product=config.product,
                domain=config.domain,
                lead_hour=hour,
                filename=source["filename"],
                native_url=source["native_url"],
                expected_nwm_version=version,
            )
        )
    return tuple(results)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(_BLOCK_SIZE), b""):
            digest.update(block)
    return digest.hexdigest()


def _validate_native_source(path: Path, source: NativeBulkSource) -> dict[str, Any]:
    """Revalidate scientific source identity before publishing a downloaded file."""
    import xarray as xr

    config = ForecastConfig(
        date=source.forecast_date,
        cycle=source.forecast_cycle,
        product=source.product,
        domain=source.domain,
    )
    with xr.open_dataset(
        path,
        engine="h5netcdf",
        decode_cf=False,
        mask_and_scale=False,
        cache=False,
    ) as ds:
        contract = inspect_native_channel_dataset(ds)
        if contract.nwm_version.removeprefix("v") != source.expected_nwm_version:
            raise ValueError(
                "Native NWM version disagrees with expected operational version"
            )
        if ds.attrs.get("model_configuration") != source.product:
            raise ValueError(
                "Native model configuration disagrees with requested product"
            )
        if ds.attrs.get("model_output_type") != config.spec.channel_family:
            raise ValueError("Native channel family disagrees with requested product")
        epoch = np.datetime64("1970-01-01T00:00:00", "m")
        reference = epoch + np.timedelta64(contract.reference_minutes, "m")
        valid = epoch + np.timedelta64(contract.valid_minutes, "m")
        config.validate_timestamps(source.lead_hour, valid, reference)
    return asdict(contract)


def _existing_receipt(
    path: Path, manifest: Path, source: NativeBulkSource, expected_sha256: str | None
) -> NativeBulkReceipt | None:
    if path.is_symlink() or manifest.is_symlink():
        raise FileExistsError("Refusing to reuse a symlinked destination or manifest")
    if not path.exists() and not manifest.exists():
        return None
    if not path.is_file() or not manifest.is_file():
        raise FileExistsError(
            "Existing destination/manifest is incomplete; manual review required"
        )
    try:
        record = json.loads(manifest.read_text())
    except (ValueError, OSError) as exc:
        raise FileExistsError("Cannot verify existing manifest") from exc
    if record.get("source") != asdict(source) or record.get("status") != "VERIFIED":
        raise FileExistsError(
            "Existing file has different source identity or invalid manifest"
        )
    size = record.get("size_bytes")
    digest = record.get("sha256")
    if (
        not isinstance(size, int)
        or isinstance(size, bool)
        or size <= 0
        or not isinstance(digest, str)
        or not _SHA256.fullmatch(digest)
        or path.stat().st_size != size
        or _sha256_file(path) != digest
        or (expected_sha256 is not None and digest != expected_sha256)
    ):
        raise FileExistsError("Existing local file failed size or SHA-256 check")
    return NativeBulkReceipt(
        "reused_local_only",
        path,
        manifest,
        size,
        digest,
        str(record.get("generation", "")),
        str(record.get("etag", "")),
    )


def stage_native_bulk_lead(
    config: ForecastConfig,
    hour: int,
    destination_dir: str | Path,
    *,
    expected_sha256: str | None = None,
    timeout_seconds: float = 60.0,
) -> NativeBulkReceipt:
    """Stage one complete GCS native lead, validating data before publication.

    No existing target is overwritten. Existing verified local results may be
    reused without HTTP, but that does not establish current remote freshness.
    Manifest publication follows data publication; a crash between them leaves
    an incomplete state that must be resolved by a later recovery feature.
    """
    (source,) = plan_native_bulk_leads(config, start_hour=hour, end_hour=hour)
    if expected_sha256 is not None and (
        not isinstance(expected_sha256, str) or not _SHA256.fullmatch(expected_sha256)
    ):
        raise ValueError("expected_sha256 must be a lowercase 64-digit SHA-256")
    if isinstance(timeout_seconds, bool) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")

    destination_dir = Path(destination_dir).expanduser()
    if destination_dir.is_symlink():
        raise ValueError("Refusing symlinked native bulk destination directory")
    path = destination_dir / source.filename
    manifest = destination_dir / f"{source.filename}.manifest.json"
    existing = _existing_receipt(path, manifest, source, expected_sha256)
    if existing is not None:
        return existing
    destination_dir.mkdir(parents=True, exist_ok=True)

    return _stage_native_file(
        path,
        manifest,
        request_url=source.native_url,
        source_record=asdict(source),
        validate_source=lambda candidate: _validate_native_source(candidate, source),
        expected_sha256=expected_sha256,
        timeout_seconds=timeout_seconds,
    )


def _checked_response_metadata(
    response,
    *,
    request_url: str,
    expected_generation: str | None,
    expected_size_bytes: int | None,
    expected_etag: str | None,
) -> tuple[int, dict[str, str]]:
    """Check transfer identity before reading any native payload bytes."""
    if response.status != 200:
        raise OSError(f"Unexpected HTTP status: {response.status}")
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise OSError("Compressed HTTP transfer encoding is unsupported")
    generation = response.headers.get("x-goog-generation")
    if not generation:
        raise OSError("Remote response lacks GCS object generation")
    content_length = response.headers.get("Content-Length")
    if not content_length or not content_length.isdigit() or int(content_length) <= 0:
        raise OSError("Remote response lacks valid Content-Length")
    declared = int(content_length)
    etag = response.headers.get("ETag", "")
    if expected_generation is not None:
        if generation != expected_generation:
            raise ValueError("Remote GCS generation differs from source snapshot")
        if response.geturl() != request_url:
            raise ValueError("Remote response URL differs from the pinned source URL")
    if expected_size_bytes is not None and declared != expected_size_bytes:
        raise ValueError("Remote Content-Length differs from source snapshot")
    if expected_etag is not None and etag != expected_etag:
        raise ValueError("Remote ETag differs from source snapshot")
    return declared, {"generation": generation, "etag": etag}


def _copy_native_payload(response, output, declared: int) -> tuple[int, str]:
    """Copy and hash the response with the existing 1 MiB memory bound."""
    digest = hashlib.sha256()
    received = 0
    while True:
        block = response.read(_BLOCK_SIZE)
        if not block:
            break
        if not isinstance(block, (bytes, bytearray, memoryview)):
            raise TypeError("HTTP stream returned non-bytes data")
        received += len(block)
        if received > declared:
            raise ValueError("Downloaded response exceeds declared source size")
        output.write(block)
        digest.update(block)
    return received, digest.hexdigest()


def _stage_native_file(
    path: Path,
    manifest: Path,
    *,
    request_url: str,
    source_record: dict[str, Any],
    validate_source: Callable[[Path], dict[str, Any]],
    expected_sha256: str | None = None,
    timeout_seconds: float = 60.0,
    expected_generation: str | None = None,
    expected_size_bytes: int | None = None,
    expected_etag: str | None = None,
    manifest_metadata: dict[str, Any] | None = None,
) -> NativeBulkReceipt:
    """Shared bounded transfer and exclusive publication for validated callers.

    The caller validates identities, destination and any local reuse before
    invoking this helper. Optional snapshot fields bind a transfer to remote
    metadata observed during preflight. Existing forecast callers retain their
    original receipt and validation contract.
    """
    destination_dir = path.parent

    temp_path: Path | None = None
    temp_manifest: Path | None = None
    try:
        fd, name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".part", dir=destination_dir
        )
        temp_path = Path(name)
        response_meta = {}
        request = Request(
            request_url,
            headers={
                "User-Agent": "streamflow-getter-nwm-bulk-g4a",
                "Accept-Encoding": "identity",
            },
        )
        with (
            os.fdopen(fd, "wb") as output,
            urlopen(request, timeout=timeout_seconds) as response,
        ):
            declared, response_meta = _checked_response_metadata(
                response,
                request_url=request_url,
                expected_generation=expected_generation,
                expected_size_bytes=expected_size_bytes,
                expected_etag=expected_etag,
            )
            received, file_hash = _copy_native_payload(response, output, declared)
            output.flush()
            os.fsync(output.fileno())
        if received != declared:
            raise ValueError("Downloaded response is shorter than declared source size")
        if expected_sha256 is not None and file_hash != expected_sha256:
            raise ValueError("Downloaded SHA-256 disagrees with expected source hash")
        contract = validate_source(temp_path)
        receipt_data = {
            **(manifest_metadata or {}),
            "schema": 1,
            "status": "VERIFIED",
            "source": source_record,
            "size_bytes": received,
            "sha256": file_hash,
            **response_meta,
            "contract": contract,
            "verified_at_utc": datetime.now(UTC).isoformat(),
        }
        manifest_fd, manifest_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".manifest.part", dir=destination_dir
        )
        temp_manifest = Path(manifest_name)
        with os.fdopen(manifest_fd, "w", encoding="utf-8") as output:
            json.dump(receipt_data, output, indent=2, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        try:
            os.link(temp_path, path)
        except FileExistsError as exc:
            raise FileExistsError(
                "Existing native destination was not overwritten"
            ) from exc
        try:
            os.link(temp_manifest, manifest)
        except FileExistsError as exc:
            raise FileExistsError(
                "Existing native manifest was not overwritten"
            ) from exc
        return NativeBulkReceipt(
            "published",
            path,
            manifest,
            received,
            file_hash,
            response_meta["generation"],
            response_meta["etag"],
        )
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
        if temp_manifest is not None:
            temp_manifest.unlink(missing_ok=True)
