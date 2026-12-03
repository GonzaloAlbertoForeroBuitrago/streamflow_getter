"""Explicit recovery of an orphaned NWM native file after an interrupted publish.

This module intentionally does NOT alter G4a's normal behavior: incomplete
file/manifest pairs remain blocked. A caller must explicitly provide the
expected complete-file SHA-256 and opt into a fresh remote transfer.

An orphan is reconciled only if its bytes, native scientific metadata, and a
newly acquired source (including GCS generation metadata) all agree. Neither
an orphaned file nor an existing manifest is overwritten or silently deleted.
"""
from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import re
import tempfile

from streamflow_getter.nwm_bulk import (
    NativeBulkReceipt,
    _existing_receipt,
    _sha256_file,
    _validate_native_source,
    plan_native_bulk_leads,
    stage_native_bulk_lead,
)
from streamflow_getter.operational_nwm import ForecastConfig

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


def recover_orphan_native_lead(
    config: ForecastConfig,
    hour: int,
    destination_dir: str | Path,
    *,
    expected_sha256: str,
    timeout_seconds: float = 60.0,
) -> NativeBulkReceipt:
    """Reconcile a file-without-manifest through a fresh verified download.

    The orphan is never overwritten. A new manifest is exclusively hard-linked
    from a independently verified temporary staging directory on the SAME
    filesystem only after:
      1. Orphan SHA-256 and scientific source metadata match the request;
      2. A fresh G4a download matches the expected SHA-256 and metadata;
      3. Orphan content is rehashed just before manifest publication.

    Successful manifest provenance (GCS generation and ETag) belongs to the
    fresh independent download of the *same bytes*, not to the interrupted
    original transfer. The normal G4a API remains strict by default.

    This routine is deliberately NOT safe against hostile/uncooperative local
    file mutation during recovery; use in a trusted exclusive workspace.
    """
    if not isinstance(expected_sha256, str) or not _SHA256.fullmatch(expected_sha256):
        raise ValueError("expected_sha256 must be a lowercase 64-character SHA-256")
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")

    source, = plan_native_bulk_leads(config, start_hour=hour, end_hour=hour)
    destination = Path(destination_dir).expanduser()
    if destination.is_symlink() or not destination.is_dir():
        raise ValueError("Destination must be an existing non-symlink directory")
    orphan = destination / source.filename
    manifest = destination / (source.filename + ".manifest.json")
    if orphan.is_symlink() or manifest.is_symlink():
        raise FileExistsError("Refusing symlinked orphan source or manifest")
    if manifest.exists():
        raise FileExistsError("A manifest already exists; use normal G4a reuse or review it manually")
    if not orphan.is_file():
        raise FileNotFoundError("No regular orphan file without manifest to reconcile")
    if _sha256_file(orphan) != expected_sha256:
        raise ValueError("Orphan SHA-256 does not match the required expected hash")
    contract = _validate_native_source(orphan, source)

    # Do not update or delete 'orphan'. Use a temporary verified G4a download
    # in the same destination directory to enable safe exclusive hard links.
    with tempfile.TemporaryDirectory(prefix=f".{source.filename}.reverify-", dir=destination) as tmp:
        receipt = stage_native_bulk_lead(
            config,
            hour,
            Path(tmp),
            expected_sha256=expected_sha256,
            timeout_seconds=timeout_seconds,
        )
        if receipt.sha256 != expected_sha256 or not receipt.generation:
            raise ValueError("Fresh download failed source-hash or generation validation")
        if _validate_native_source(receipt.path, source) != contract:
            raise ValueError("Scientific contract differs between orphan and fresh source")
        if orphan.is_symlink() or not orphan.is_file() or _sha256_file(orphan) != receipt.sha256:
            raise ValueError("Orphan was changed while remote revalidation was in progress")
        if manifest.exists() or manifest.is_symlink():
            raise FileExistsError("A manifest appeared during recovery; refusing overwrite")
        # Both are on the same filesystem because 'tmp' is inside destination.
        # This NEVER clobbers another writer's manifest.
        try:
            os.link(receipt.manifest_path, manifest)
        except FileExistsError as exc:
            raise FileExistsError("Another writer published a manifest during recovery") from exc

    verified = _existing_receipt(orphan, manifest, source, expected_sha256)
    if verified is None:
        raise RuntimeError("Recovered manifest could not be verified")
    return replace(verified, disposition="recovered_after_remote_revalidation")
