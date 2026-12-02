"""G4c: offline, lossless Zarr ingestion of an already VERIFIED G4b NWM cycle.

No remote I/O or changes to existing operational readers. The G4a/G4b hashes,
source identities and scientific contracts are checked again before ingestion;
all native flow values are checked again after conversion. Writes are built in
an unpublished temporary directory and only published after verification.

Initial supported backend: Zarr 3 Blosc Zstd, (reach, lead) raw int32 layout.
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any

import numpy as np

from streamflow_getter.nwm_bulk import (
    NativeBulkReceipt,
    plan_native_bulk_leads,
)
from streamflow_getter.nwm_bulk_contract import (
    NativeChannelContract,
    validate_same_cycle,
)
from streamflow_getter.nwm_bulk_cycle import _read_verified_contract
from streamflow_getter.operational_nwm import ForecastConfig

_FILE_BLOCK = 1 << 20
_HASH = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class BulkStoreReceipt:
    """One independently verifiable published Zarr store."""
    path: Path
    manifest_path: Path
    matrix_sha256: str
    source_cycle_sha256: str
    feature_count: int
    lead_hours: tuple[int, ...]
    disposition: str


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as src:
        for block in iter(lambda: src.read(_FILE_BLOCK), b""):
            digest.update(block)
    return digest.hexdigest()


def _regular_file(path: Path, label: str) -> None:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} must be an existing regular non-symlink file: {path}")


def _safe_basename(name: Any) -> str:
    if (not isinstance(name, str) or not name or Path(name).name != name
            or name in (".", "..") or "\\" in name or "/" in name):
        raise ValueError("Untrusted filename in cycle manifest")
    return name


def _load_cycle(cycle_manifest: Path):
    """Validate the G4b cycle, G4a receipts and local content without HTTP."""
    _regular_file(cycle_manifest, "G4b cycle manifest")
    record = json.loads(cycle_manifest.read_text(encoding="utf-8"))
    if not isinstance(record, dict) or record.get("schema") != 1 or record.get("status") != "VERIFIED" or record.get("kind") != "nwm_native_forecast_cycle":
        raise ValueError("Not a verified G4b native forecast cycle manifest")
    simulation = record.get("simulation")
    network = record.get("network")
    leads = record.get("leads")
    if not isinstance(simulation, dict) or not isinstance(network, dict) or not isinstance(leads, list) or not leads:
        raise ValueError("Missing G4b simulation/network/leads metadata")
    config = ForecastConfig(
        date=simulation["date"], cycle=simulation["cycle"],
        product=simulation["product"], domain=simulation["domain"],
    )
    if simulation.get("expected_nwm_version") is None or config.product != "short_range" or config.domain != "conus":
        raise ValueError("G4c initially supports verified CONUS short_range forecast cycles")
    hours = [row.get("lead_hour") if isinstance(row, dict) else None for row in leads]
    if any(type(hour) is not int for hour in hours) or hours != list(range(hours[0], hours[-1] + 1)):
        raise ValueError("G4c requires contiguous ordered forecast leads")
    sources = plan_native_bulk_leads(config, start_hour=hours[0], end_hour=hours[-1])
    if [source.lead_hour for source in sources] != hours or sources[0].expected_nwm_version != simulation["expected_nwm_version"]:
        raise ValueError("Cycle forecast source identity disagrees with G4a planning")

    contracts: list[NativeChannelContract] = []
    paths: list[Path] = []
    trusted_rows: list[dict] = []
    actual_size = 0
    for source, row in zip(sources, leads, strict=True):
        if not isinstance(row, dict) or row.get("lead_hour") != source.lead_hour:
            raise ValueError("Malformed lead in G4b cycle")
        name = _safe_basename(row.get("filename"))
        manifest_name = _safe_basename(row.get("manifest_filename"))
        if name != source.filename or manifest_name != source.filename + ".manifest.json":
            raise ValueError("G4b lead names do not match resolved source")
        path = cycle_manifest.parent / name
        manifest_path = cycle_manifest.parent / manifest_name
        _regular_file(path, "Native source")
        _regular_file(manifest_path, "G4a lead manifest")
        size = row.get("size_bytes")
        digest = row.get("sha256")
        if (type(size) is not int or size <= 0 or not isinstance(digest, str)
                or not _HASH.fullmatch(digest) or path.stat().st_size != size
                or _file_digest(path) != digest):
            raise ValueError(f"Native source checksum/size mismatch: f{source.lead_hour:03d}")
        receipt = NativeBulkReceipt(
            disposition="reused_local_only", path=path, manifest_path=manifest_path,
            size_bytes=size, sha256=digest,
            generation=str(row.get("generation", "")), etag=str(row.get("etag", "")),
        )
        contract = _read_verified_contract(manifest_path, source, receipt)
        per_lead = json.loads(manifest_path.read_text(encoding="utf-8"))
        epoch = np.datetime64("1970-01-01T00:00:00", "m")
        config.validate_timestamps(
            source.lead_hour,
            epoch + np.timedelta64(contract.valid_minutes, "m"),
            epoch + np.timedelta64(contract.reference_minutes, "m"),
        )
        if (per_lead.get("generation") != row.get("generation")
                or per_lead.get("etag") != row.get("etag")
                or contract.valid_minutes != row.get("valid_minutes")):
            raise ValueError(f"Cycle/lead provenance mismatch: f{source.lead_hour:03d}")
        paths.append(path)
        contracts.append(contract)
        trusted_rows.append({key: row[key] for key in (
            "lead_hour", "valid_minutes", "filename", "manifest_filename",
            "size_bytes", "sha256", "generation", "etag")})
        actual_size += size
    validate_same_cycle(contracts, hours)
    c = contracts[0]
    expected_network = {
        "feature_count": c.feature_count,
        "ordered_feature_sha256": c.ordered_feature_sha256,
        "nwm_version": c.nwm_version,
        "reference_minutes": c.reference_minutes,
        "raw_dtype": c.raw_dtype,
        "units": c.units,
        "missing_value": c.missing_value,
        "scale_dtype": c.scale_dtype,
        "scale_bits_hex": c.scale_bits_hex,
        "offset_dtype": c.offset_dtype,
        "offset_bits_hex": c.offset_bits_hex,
    }
    if network != expected_network or record.get("total_source_bytes") != actual_size:
        raise ValueError("G4b network or total source-byte manifest mismatch")
    return record, paths, contracts, tuple(hours), trusted_rows


def _matrix_stats(arr: Any, rows: int, cols: int, block_rows: int, fill: int) -> tuple[str, int, int]:
    if tuple(arr.shape) != (rows, cols) or np.dtype(arr.dtype) != np.dtype("int32"):
        raise ValueError("Published store has incorrect shape/dtype")
    digest = hashlib.sha256()
    missing = zeros = 0
    for start in range(0, rows, block_rows):
        block = np.asarray(arr[start:start + block_rows, :])
        if block.dtype != np.dtype("int32"):
            raise ValueError("Store returned non-native discharge values")
        digest.update(block.tobytes(order="C"))
        missing += int(np.count_nonzero(block == fill))
        zeros += int(np.count_nonzero(block == 0))
    return digest.hexdigest(), missing, zeros


def _load_existing_store(target: Path, desired: dict, *, block_rows: int) -> BulkStoreReceipt:
    _regular_file(target / "manifest.json", "Zarr store manifest")
    _regular_file(target / "_SUCCESS", "Zarr complete marker")
    _regular_file(target / "feature_ids.npy", "Zarr feature ID vector")
    found = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    if found != desired:
        raise FileExistsError("Existing output has a different source/configuration")
    ids = np.load(target / "feature_ids.npy", mmap_mode="r", allow_pickle=False)
    if ids.dtype != np.dtype("int64") or ids.size != desired["feature_count"]:
        raise ValueError("Existing store has wrong feature-ID dimension/dtype")
    ids_hash = hashlib.sha256(np.asarray(ids).astype("<i8", copy=False).tobytes()).hexdigest()
    if ids_hash != desired["ordered_feature_sha256"]:
        raise ValueError("Existing store feature IDs changed")
    import zarr
    arr = zarr.open_array(str(target / "raw_flow.zarr"), mode="r")
    actual, missing, zeros = _matrix_stats(
        arr, ids.size, len(desired["lead_hours"]), block_rows, desired["network"]["missing_value"]
    )
    if actual != desired["matrix_sha256"] or missing != desired["missing_count"] or zeros != desired["valid_zero_count"]:
        raise ValueError("Existing store raw values/counts changed")
    return BulkStoreReceipt(
        path=target, manifest_path=target / "manifest.json",
        matrix_sha256=actual, source_cycle_sha256=desired["source_cycle_sha256"],
        feature_count=int(ids.size), lead_hours=tuple(desired["lead_hours"]),
        disposition="reused_verified_store",
    )


def ingest_verified_native_cycle(
    cycle_manifest_path: str | Path,
    store_dir: str | Path,
    *,
    chunk_rows: int = 16384,
    block_rows: int = 16384,
    hdf5_cache_mib: int = 16,
    expected_matrix_sha256: str | None = None,
) -> BulkStoreReceipt:
    """Create/reuse a verified Zarr 3 raw-int32 store from an existing G4b cycle.

    No source downloading. A G4a/G4b content hash and metadata recheck occurs
    before conversion. The source file bytes are rechecked after conversion.
    Full source-vs-store raw-integer parity is checked before publication.
    A lock prevents cooperating writers targeting the same output concurrently.
    A crashed writer may leave a `.lock`; inspect before removing manually.
    """
    for name, val in (("chunk_rows", chunk_rows), ("block_rows", block_rows), ("hdf5_cache_mib", hdf5_cache_mib)):
        if type(val) is not int or val < 1:
            raise ValueError(f"{name} must be a positive integer")
    if expected_matrix_sha256 is not None and (not isinstance(expected_matrix_sha256, str) or not _HASH.fullmatch(expected_matrix_sha256)):
        raise ValueError("expected_matrix_sha256 must be lowercase SHA-256")
    source_manifest = Path(cycle_manifest_path).expanduser()
    target = Path(store_dir).expanduser()
    if target.is_symlink() or target == source_manifest.parent or target.parent == source_manifest.parent:
        raise ValueError("Output must be a separate non-symlink directory")
    if target.exists() and not target.is_dir():
        raise FileExistsError("Store target exists but is not a directory")
    record, paths, contracts, hours, rows = _load_cycle(source_manifest)
    c = contracts[0]
    if c.raw_dtype != "int32" or c.feature_count < 1:
        raise ValueError("G4c requires native int32 discharge and nonempty network")
    target.parent.mkdir(parents=True, exist_ok=True)
    lock = target.with_name(target.name + ".lock")
    fd = None
    owns_lock = False
    pending: Path | None = None
    try:
        fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        owns_lock = True
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = None
            handle.write(f"pid={os.getpid()}\n")
            handle.flush()
            os.fsync(handle.fileno())

        if target.exists() and not target.is_dir():
            raise FileExistsError("Store target is not a directory")
        cycle_sha = _file_digest(source_manifest)
        if target.exists():
            existing_path = target / "manifest.json"
            _regular_file(existing_path, "Existing store manifest")
            existing = json.loads(existing_path.read_text(encoding="utf-8"))
            if expected_matrix_sha256 is not None and existing.get("matrix_sha256") != expected_matrix_sha256:
                raise ValueError("Existing store differs from expected matrix SHA-256")
            desired = {
                "schema": 1, "status": "VERIFIED", "kind": "nwm_bulk_zarr3_zstd",
                "source_cycle_manifest": source_manifest.name,
                "source_cycle_sha256": cycle_sha,
                "simulation": record["simulation"], "network": record["network"],
                "source_leads": rows, "feature_count": c.feature_count,
                "ordered_feature_sha256": c.ordered_feature_sha256,
                "lead_hours": list(hours),
                "valid_minutes": [t.valid_minutes for t in contracts],
                "chunk_shape": [min(chunk_rows, c.feature_count), len(hours)],
                "raw_dtype": "int32", "compression": "blosc-zstd-shuffle-level3",
                "matrix_sha256": existing.get("matrix_sha256"),
                "missing_count": existing.get("missing_count"),
                "valid_zero_count": existing.get("valid_zero_count"),
            }
            return _load_existing_store(target, desired, block_rows=block_rows)

        pending = Path(tempfile.mkdtemp(prefix=f".{target.name}.pending-", dir=target.parent))
        import h5py
        import zarr

        with h5py.File(paths[0], "r") as first:
            ids = np.asarray(first["feature_id"][:])
        if (ids.dtype.kind not in "iu" or ids.size != c.feature_count
                or np.any(ids <= 0)):
            raise ValueError("Native feature IDs are invalid")
        # G4a already validated uniqueness before verifying and publishing each
        # source. Here the exact ordered-ID hash, bound to rechecked source-file
        # SHA-256, establishes that those validated IDs have not changed.
        # Avoid materializing a second 2.8M-item sorted copy via np.unique.
        normalized = ids.astype("<i8", copy=False)
        if hashlib.sha256(normalized.tobytes(order="C")).hexdigest() != c.ordered_feature_sha256:
            raise ValueError("Native feature IDs disagree with verified network fingerprint")
        np.save(pending / "feature_ids.npy", normalized.astype(np.int64, copy=False), allow_pickle=False)

        arr = zarr.create_array(
            store=str(pending / "raw_flow.zarr"),
            shape=(c.feature_count, len(hours)),
            chunks=(min(chunk_rows, c.feature_count), len(hours)),
            dtype="int32", fill_value=c.missing_value,
            compressors=zarr.codecs.BloscCodec(cname="zstd", clevel=3, shuffle="shuffle"),
            zarr_format=3,
        )
        wrote = hashlib.sha256()
        missing = zeros = 0
        with ExitStack() as stack:
            vectors = []
            for path in paths:
                handle = stack.enter_context(h5py.File(path, "r", rdcc_nbytes=hdf5_cache_mib * (1 << 20)))
                vector = handle["streamflow"]
                if tuple(vector.shape) != (c.feature_count,) or np.dtype(vector.dtype) != np.dtype("int32"):
                    raise ValueError("Native discharge shape/dtype mismatch")
                vectors.append(vector)
            for begin in range(0, c.feature_count, block_rows):
                end = min(begin + block_rows, c.feature_count)
                block = np.empty((end - begin, len(hours)), dtype="int32")
                for i, vector in enumerate(vectors):
                    block[:, i] = vector[begin:end]
                arr[begin:end, :] = block
                wrote.update(block.tobytes(order="C"))
                missing += int(np.count_nonzero(block == c.missing_value))
                zeros += int(np.count_nonzero(block == 0))
        digest = wrote.hexdigest()
        if expected_matrix_sha256 is not None and digest != expected_matrix_sha256:
            raise ValueError("New store differs from expected raw matrix SHA-256")

        reader = zarr.open_array(str(pending / "raw_flow.zarr"), mode="r")
        read_digest, read_missing, read_zeros = _matrix_stats(
            reader, c.feature_count, len(hours), block_rows, c.missing_value
        )
        if (read_digest != digest or read_missing != missing or read_zeros != zeros):
            raise ValueError("Full Zarr raw-matrix parity failed")
        for path, row in zip(paths, rows, strict=True):
            if path.stat().st_size != row["size_bytes"] or _file_digest(path) != row["sha256"]:
                raise ValueError("Native source changed during conversion")
        if _file_digest(source_manifest) != cycle_sha:
            raise ValueError("Cycle manifest changed during conversion")
        out = {
            "schema": 1, "status": "VERIFIED", "kind": "nwm_bulk_zarr3_zstd",
            "source_cycle_manifest": source_manifest.name,
            "source_cycle_sha256": cycle_sha,
            "simulation": record["simulation"], "network": record["network"],
            "source_leads": rows, "feature_count": c.feature_count,
            "ordered_feature_sha256": c.ordered_feature_sha256,
            "lead_hours": list(hours),
            "valid_minutes": [t.valid_minutes for t in contracts],
            "chunk_shape": [min(chunk_rows, c.feature_count), len(hours)],
            "raw_dtype": "int32", "compression": "blosc-zstd-shuffle-level3",
            "matrix_sha256": digest, "missing_count": missing, "valid_zero_count": zeros,
        }
        # Full meta and success marker are written before publication.
        (pending / "manifest.json").write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        (pending / "_SUCCESS").write_text("Exact raw-int32 parity validated\n", encoding="utf-8")
        if target.exists():
            raise FileExistsError("Store appeared during conversion: no overwrite")
        os.rename(pending, target)
        pending = None
        return BulkStoreReceipt(
            path=target, manifest_path=target / "manifest.json", matrix_sha256=digest,
            source_cycle_sha256=cycle_sha, feature_count=c.feature_count,
            lead_hours=hours, disposition="published_store",
        )
    finally:
        if fd is not None:
            os.close(fd)
        if pending is not None and pending.is_dir():
            shutil.rmtree(pending)
        if owns_lock:
            lock.unlink(missing_ok=True)
