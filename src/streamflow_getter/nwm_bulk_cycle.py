"""G4b: strict, resumable *per-lead* staging for one operational NWM cycle.

This orchestration calls the already-validated G4a single-lead downloader;
it does not implement array conversion, Zarr stores, CLI, or cross-cycle merging.

The cycle manifest is published only after all requested per-lead files have
verified manifests and their source network/time/CF metadata are compatible.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
import json
import os
from pathlib import Path
import re
import tempfile

from streamflow_getter.nwm_bulk import (
    NativeBulkReceipt,
    plan_native_bulk_leads,
    stage_native_bulk_lead,
)
from streamflow_getter.nwm_bulk_contract import (
    NativeChannelContract,
    validate_same_cycle,
)
from streamflow_getter.operational_nwm import ForecastConfig

_SHA256 = re.compile(r"[a-f0-9]{64}\Z")
_CONTRACT_FIELDS = {item.name for item in fields(NativeChannelContract)}


@dataclass(frozen=True)
class NativeBulkCycleReceipt:
    """Source-byte-verified cycle receipt, not a full-array data-store receipt."""

    disposition: str
    manifest_path: Path
    lead_receipts: tuple[NativeBulkReceipt, ...]
    feature_count: int
    ordered_feature_sha256: str
    total_source_bytes: int


def _read_verified_contract(manifest_path: Path, source, receipt: NativeBulkReceipt) -> NativeChannelContract:
    """Read the recorded scientific contract after G4a verifies its file hash."""
    if manifest_path.is_symlink():
        raise ValueError(f"Symlinked lead manifest is not supported: {manifest_path}")
    record = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(record, dict) or record.get("status") != "VERIFIED":
        raise ValueError(f"Lead manifest is not VERIFIED: {manifest_path}")
    if record.get("source") != asdict(source):
        raise ValueError(f"Lead manifest has wrong source identity: {manifest_path}")
    if record.get("sha256") != receipt.sha256 or record.get("size_bytes") != receipt.size_bytes:
        raise ValueError(f"Lead manifest disagrees with verified file receipt: {manifest_path}")
    raw = record.get("contract")
    if not isinstance(raw, dict) or set(raw) != _CONTRACT_FIELDS:
        raise ValueError(f"Lead manifest has missing/unknown scientific fields: {manifest_path}")
    contract = NativeChannelContract(**raw)
    if (
        type(contract.feature_count) is not int or contract.feature_count < 1
        or not isinstance(contract.ordered_feature_sha256, str)
        or not _SHA256.fullmatch(contract.ordered_feature_sha256)
        or not isinstance(contract.nwm_version, str)
        or contract.nwm_version.removeprefix("v") != source.expected_nwm_version
        or type(contract.reference_minutes) is not int
        or type(contract.valid_minutes) is not int
    ):
        raise ValueError(f"Lead manifest has invalid scientific identity: {manifest_path}")
    return contract


def _write_manifest_exclusive(path: Path, content: dict) -> str:
    """Publish a complete manifest via same-directory temporary file + hard link."""
    if path.is_symlink():
        raise FileExistsError(f"Refusing symlinked cycle manifest: {path}")
    if path.exists():
        if not path.is_file():
            raise FileExistsError(f"Cycle manifest path is not a file: {path}")
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise FileExistsError(f"Cycle manifest is not readable JSON: {path}") from exc
        if old != content:
            raise FileExistsError(
                f"Existing cycle manifest differs from currently verified leads: {path}"
            )
        return "reused_verified_cycle"

    fd, filename = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=path.parent)
    pending = Path(filename)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(content, output, sort_keys=True, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        try:
            os.link(pending, path)
        except FileExistsError as exc:
            raise FileExistsError(f"Cycle manifest appeared during publication: {path}") from exc
        return "published_cycle"
    finally:
        pending.unlink(missing_ok=True)


def stage_native_bulk_cycle(
    config: ForecastConfig,
    destination_dir: str | Path,
    *,
    start_hour: int = 1,
    end_hour: int = 18,
    expected_sha256_by_lead: Mapping[int, str] | None = None,
    timeout_seconds: float = 60.0,
) -> NativeBulkCycleReceipt:
    """Stage exact forecast leads sequentially; publish manifest only after parity.

    Per-lead G4a files/manifests are preserved on failure. Retrying rehashes and
    reuses previously verified leads; incomplete or mismatched data are never
    silently overwritten. This is a *per-file* resume, not HTTP range resume.
    No optimistic full-cycle manifest is published on a partial failure.
    """
    sources = plan_native_bulk_leads(
        config, start_hour=start_hour, end_hour=end_hour
    )
    expected = {} if expected_sha256_by_lead is None else expected_sha256_by_lead
    if not isinstance(expected, Mapping):
        raise TypeError("expected_sha256_by_lead must be a lead->SHA256 mapping")
    allowed = {source.lead_hour for source in sources}
    for hour, digest in expected.items():
        if type(hour) is not int or hour not in allowed:
            raise ValueError("Expected SHA-256 supplied for an invalid or unrequested lead")
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise ValueError("Expected SHA-256 must be a 64-character lowercase hexadecimal string")

    destination = Path(destination_dir).expanduser()
    if destination.is_symlink():
        raise ValueError("Refusing symlinked cycle destination directory")
    receipts: list[NativeBulkReceipt] = []
    contracts: list[NativeChannelContract] = []
    for source in sources:
        receipt = stage_native_bulk_lead(
            config,
            source.lead_hour,
            destination,
            expected_sha256=expected.get(source.lead_hour),
            timeout_seconds=timeout_seconds,
        )
        contract = _read_verified_contract(receipt.manifest_path, source, receipt)
        receipts.append(receipt)
        contracts.append(contract)

    hours = [source.lead_hour for source in sources]
    validate_same_cycle(contracts, hours)
    common = contracts[0]
    record = {
        "schema": 1,
        "status": "VERIFIED",
        "kind": "nwm_native_forecast_cycle",
        "simulation": {
            "date": config.date,
            "cycle": config.cycle,
            "product": config.product,
            "domain": config.domain,
            "expected_nwm_version": sources[0].expected_nwm_version,
        },
        "network": {
            "feature_count": common.feature_count,
            "ordered_feature_sha256": common.ordered_feature_sha256,
            "nwm_version": common.nwm_version,
            "reference_minutes": common.reference_minutes,
            "raw_dtype": common.raw_dtype,
            "units": common.units,
            "missing_value": common.missing_value,
            "scale_dtype": common.scale_dtype,
            "scale_bits_hex": common.scale_bits_hex,
            "offset_dtype": common.offset_dtype,
            "offset_bits_hex": common.offset_bits_hex,
        },
        "leads": [
            {
                "lead_hour": source.lead_hour,
                "valid_minutes": contract.valid_minutes,
                "filename": source.filename,
                "manifest_filename": receipt.manifest_path.name,
                "size_bytes": receipt.size_bytes,
                "sha256": receipt.sha256,
                "generation": receipt.generation,
                "etag": receipt.etag,
            }
            for source, receipt, contract in zip(sources, receipts, contracts, strict=True)
        ],
        "total_source_bytes": sum(receipt.size_bytes for receipt in receipts),
    }
    destination.mkdir(parents=True, exist_ok=True)
    manifest = destination / (
        f"cycle_f{hours[0]:03d}_f{hours[-1]:03d}.manifest.json"
    )
    disposition = _write_manifest_exclusive(manifest, record)
    return NativeBulkCycleReceipt(
        disposition=disposition,
        manifest_path=manifest,
        lead_receipts=tuple(receipts),
        feature_count=common.feature_count,
        ordered_feature_sha256=common.ordered_feature_sha256,
        total_source_bytes=record["total_source_bytes"],
    )
