"""G5: read-only, bounded queries against a VERIFIED G4c NWM raw Zarr store.

The store represents a single forecast initialization (not a time-series of
multiple forecast cycles). No HTTP, download, rewriting, or state mutation.

Opening validates the manifest, network identity, UTC semantics, shape and
encoding. The full raw matrix was checked by G4c at publication; reopening
only re-hashes the entire matrix when ``verify_full_matrix=True``. This is not
an immutable or cryptographically signed object store.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Iterator
import numbers

import numpy as np

from streamflow_getter.nwm_bulk_contract import decode_raw_streamflow
from streamflow_getter.operational_nwm import ForecastConfig
from streamflow_getter.operational_versions import resolve_operational_nwm_version

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class ReachQueryResult:
    """A requested-order reach-by-lead result; missing is NaN when decoded."""

    feature_ids: tuple[int, ...]
    lead_hours: tuple[int, ...]
    valid_times_utc: tuple[str, ...]
    values: np.ndarray
    units: str
    raw: bool
    missing_value: int


@dataclass(frozen=True)
class SnapshotChunk:
    """One contiguous native-network-order portion of a valid-time snapshot."""

    feature_ids: np.ndarray
    valid_time_utc: str
    lead_hour: int
    values: np.ndarray
    units: str
    raw: bool
    missing_value: int


def _regular_file(path: Path, label: str) -> None:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} must be a regular non-symlink file: {path}")


def _hash64(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise ValueError(f"Invalid {label} SHA-256")
    return value


def _native_float(dtype_name: Any, bits: Any, label: str) -> np.floating:
    dtype_map = {"float32": "<f4", "float64": "<f8"}
    if dtype_name not in dtype_map or not isinstance(bits, str):
        raise ValueError(f"Invalid {label} native encoding")
    size = np.dtype(dtype_map[dtype_name]).itemsize
    if len(bits) != 2 * size or re.fullmatch(r"[0-9a-f]+", bits) is None:
        raise ValueError(f"Invalid {label} native encoding bits")
    result = np.frombuffer(bytes.fromhex(bits), dtype=dtype_map[dtype_name])[0]
    if not np.isfinite(result):
        raise ValueError(f"Invalid nonfinite {label}")
    return result


def _parse_utc(value: str | datetime) -> datetime:
    """Require an explicit timezone, avoiding implicit local/naive UTC."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("Timestamp must be ISO 8601 with a UTC offset") from exc
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Timestamp must have an explicit UTC offset (e.g. Z)")
    return value.astimezone(timezone.utc)


def _iso_utc(minutes: int) -> str:
    return (_EPOCH + timedelta(minutes=minutes)).isoformat(timespec="seconds").replace("+00:00", "Z")


def _minutes(dt: datetime) -> int:
    seconds = (dt - _EPOCH).total_seconds()
    if seconds % 60:
        # For exact valid-time selection require on-minute matches; windows may
        # include seconds and therefore use datetime comparisons instead.
        raise ValueError("Snapshot valid time must be on an exact UTC minute")
    return int(seconds // 60)


class VerifiedNWMStore:
    """Read-only single-cycle G4c store. Construct with open_verified_nwm_store."""

    def __init__(self, path: Path, manifest: dict, ids: np.ndarray, flow: Any):
        self.path = path
        self.manifest = manifest
        self._ids = ids
        self._flow = flow
        self._missing = manifest["network"]["missing_value"]
        network = manifest["network"]
        self._scale = _native_float(network["scale_dtype"], network["scale_bits_hex"], "scale_factor")
        self._offset = _native_float(network["offset_dtype"], network["offset_bits_hex"], "add_offset")
        self.lead_hours = tuple(manifest["lead_hours"])
        self.valid_minutes = tuple(manifest["valid_minutes"])
        self.valid_times_utc = tuple(_iso_utc(m) for m in self.valid_minutes)
        self.feature_count = len(ids)
        self.forecast_init_utc = _iso_utc(network["reference_minutes"])
        self._sorted_ids = ids
        self._sorted_to_native = None
        if ids.size > 1 and not bool(np.all(ids[:-1] < ids[1:])):
            # Rare arbitrary-order hydrofabrics still work without Python dicts.
            # Only a numeric permutation (not a national dict/DataFrame) is used.
            self._sorted_to_native = np.argsort(ids, kind="stable")
            self._sorted_ids = ids[self._sorted_to_native]
            if bool(np.any(self._sorted_ids[1:] == self._sorted_ids[:-1])):
                raise ValueError("Duplicate feature IDs in verified store")

    def _rows(self, feature_ids: Any) -> tuple[np.ndarray, tuple[int, ...]]:
        try:
            requested = list(feature_ids)
        except TypeError as exc:
            raise ValueError("feature_ids must be a nonempty iterable of positive integers") from exc
        if (not requested or any(isinstance(x, (bool, np.bool_)) or not isinstance(x, numbers.Integral)
                                 or int(x) <= 0 or int(x) > np.iinfo(np.int64).max for x in requested)):
            raise ValueError("feature_ids must be a nonempty iterable of positive int64 identifiers")
        if len(requested) != len(set(int(x) for x in requested)):
            raise ValueError("Duplicate requested feature IDs")
        wanted = np.asarray(requested, dtype=np.int64)
        positions = np.searchsorted(self._sorted_ids, wanted)
        within = positions < len(self._sorted_ids)
        matched = np.zeros(len(wanted), dtype=bool)
        matched[within] = self._sorted_ids[positions[within]] == wanted[within]
        if not bool(np.all(matched)):
            raise ValueError(f"Unknown feature IDs: {wanted[~matched].tolist()[:10]}")
        if self._sorted_to_native is not None:
            positions = self._sorted_to_native[positions]
        return positions.astype(np.int64, copy=False), tuple(int(x) for x in wanted)

    def _columns(self, lead_hours: Any) -> tuple[np.ndarray, tuple[int, ...]]:
        if lead_hours is None:
            return np.arange(len(self.lead_hours), dtype=np.int64), self.lead_hours
        try:
            requested = list(lead_hours)
        except TypeError as exc:
            raise ValueError("lead_hours must be an iterable") from exc
        if (not requested or any(type(x) not in (int, np.int32, np.int64) for x in requested)
                or len(set(int(x) for x in requested)) != len(requested)):
            raise ValueError("lead_hours must contain unique integer lead hours")
        lookup = {lead: index for index, lead in enumerate(self.lead_hours)}
        if any(int(lead) not in lookup for lead in requested):
            raise ValueError("Requested lead is not present in this stored cycle")
        return np.array([lookup[int(lead)] for lead in requested], dtype=np.int64), tuple(int(x) for x in requested)

    def _decode(self, values: np.ndarray, *, raw: bool) -> np.ndarray:
        if raw:
            return values
        return decode_raw_streamflow(values, fill_value=self._missing,
                                     scale_factor=self._scale, add_offset=self._offset)

    def get_reaches(self, feature_ids: Any, *, lead_hours: Any = None, raw: bool = False) -> ReachQueryResult:
        """Select exact feature IDs in user-supplied order, with requested leads."""
        if type(raw) is not bool:
            raise ValueError("raw must be a boolean")
        rows, names = self._rows(feature_ids)
        columns, leads = self._columns(lead_hours)
        if len(rows) == 1:
            matrix = np.asarray(self._flow[int(rows[0]), :], dtype=np.int32).reshape(1, -1)
        else:
            matrix = np.asarray(self._flow.oindex[rows, :], dtype=np.int32)
        selected = np.ascontiguousarray(matrix[:, columns], dtype=np.int32)
        if selected.shape != (len(names), len(leads)):
            raise ValueError("Unexpected stored reach selection shape")
        return ReachQueryResult(
            feature_ids=names, lead_hours=leads,
            valid_times_utc=tuple(self.valid_times_utc[int(col)] for col in columns),
            values=self._decode(selected, raw=raw),
            units="encoded int32" if raw else "m3 s-1", raw=raw,
            missing_value=self._missing,
        )

    def get_window(self, feature_ids: Any, start_utc: str | datetime,
                   end_utc: str | datetime, *, raw: bool = False) -> ReachQueryResult:
        """Query one forecast initialization over a half-open [start, end) UTC window."""
        start, end = _parse_utc(start_utc), _parse_utc(end_utc)
        if end <= start:
            raise ValueError("Window end must be after start")
        leads = [lead for lead, minute in zip(self.lead_hours, self.valid_minutes, strict=True)
                 if start <= _EPOCH + timedelta(minutes=minute) < end]
        if not leads:
            raise ValueError("Window contains no valid times in this forecast cycle")
        return self.get_reaches(feature_ids, lead_hours=leads, raw=raw)

    def get_snapshot(self, valid_time_utc: str | datetime, *,
                     block_rows: int = 16384, raw: bool = False) -> Iterator[SnapshotChunk]:
        """Stream national snapshot by native-network-order blocks, never one table."""
        if type(block_rows) is not int or block_rows < 1:
            raise ValueError("block_rows must be a positive integer")
        if type(raw) is not bool:
            raise ValueError("raw must be a boolean")
        target = _minutes(_parse_utc(valid_time_utc))
        if target not in self.valid_minutes:
            raise ValueError("Snapshot valid time is not in this forecast cycle")
        column = self.valid_minutes.index(target)
        lead = self.lead_hours[column]
        iso = self.valid_times_utc[column]

        def blocks() -> Iterator[SnapshotChunk]:
            for begin in range(0, self.feature_count, block_rows):
                end = min(begin + block_rows, self.feature_count)
                values = np.asarray(self._flow[begin:end, column], dtype=np.int32).copy()
                ids = np.asarray(self._ids[begin:end], dtype=np.int64).copy()
                yield SnapshotChunk(
                    feature_ids=ids, valid_time_utc=iso, lead_hour=lead,
                    values=self._decode(values, raw=raw),
                    units="encoded int32" if raw else "m3 s-1", raw=raw,
                    missing_value=self._missing,
                )

        return blocks()


def open_verified_nwm_store(path: str | Path, *, verify_full_matrix: bool = False,
                            block_rows: int = 16384) -> VerifiedNWMStore:
    """Open a G4c-published store without network access or writes.

    Fast open checks the publication marker, metadata, ID fingerprint and array
    identity; full raw-value rehash is opt-in. Publication verification is not
    a substitute for external immutability or signing.
    """
    if type(verify_full_matrix) is not bool or type(block_rows) is not int or block_rows < 1:
        raise ValueError("verify_full_matrix must be bool and block_rows positive")
    folder = Path(path).expanduser()
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("Store must be an existing non-symlink directory")
    for name in ("manifest.json", "_SUCCESS", "feature_ids.npy"):
        _regular_file(folder / name, name)
    if (folder / "raw_flow.zarr").is_symlink() or not (folder / "raw_flow.zarr").is_dir():
        raise ValueError("Missing/nonregular Zarr array store")
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or (manifest.get("schema") != 1 or
            manifest.get("status") != "VERIFIED" or manifest.get("kind") != "nwm_bulk_zarr3_zstd"):
        raise ValueError("Store manifest is not a verified G4c Zarr store")
    simulation = manifest.get("simulation")
    network = manifest.get("network")
    if not isinstance(simulation, dict) or not isinstance(network, dict):
        raise ValueError("Missing simulation/network identity")
    config = ForecastConfig(date=simulation["date"], cycle=simulation["cycle"],
                            product=simulation["product"], domain=simulation["domain"])
    if config.product != "short_range" or config.domain != "conus":
        raise ValueError("G5 initially supports CONUS short_range")
    expected_version = resolve_operational_nwm_version(config)
    if network.get("nwm_version") != f"v{expected_version}" or simulation.get("expected_nwm_version") != expected_version:
        raise ValueError("NWM version provenance mismatch")
    length = manifest.get("feature_count")
    if type(length) is not int or length < 1 or network.get("feature_count") != length:
        raise ValueError("Invalid feature_count in store manifest")
    for key in ("matrix_sha256", "ordered_feature_sha256", "source_cycle_sha256"):
        _hash64(manifest.get(key), key)
    if network.get("ordered_feature_sha256") != manifest["ordered_feature_sha256"]:
        raise ValueError("Network ID fingerprint disagreement")
    if manifest.get("raw_dtype") != "int32" or network.get("raw_dtype") != "int32":
        raise ValueError("G5 requires native int32 streamflow")
    if network.get("units") != "m3 s-1":
        raise ValueError("Invalid native discharge units")
    fill = network.get("missing_value")
    if type(fill) is not int or not np.iinfo(np.int32).min <= fill <= np.iinfo(np.int32).max:
        raise ValueError("Invalid raw fill value")
    _native_float(network.get("scale_dtype"), network.get("scale_bits_hex"), "scale_factor")
    _native_float(network.get("offset_dtype"), network.get("offset_bits_hex"), "add_offset")
    leads = manifest.get("lead_hours")
    times = manifest.get("valid_minutes")
    chunk_shape = manifest.get("chunk_shape")
    if (not isinstance(leads, list) or not leads or any(type(v) is not int for v in leads)
            or leads != sorted(set(leads)) or not isinstance(times, list) or len(times) != len(leads)
            or any(type(m) is not int for m in times)):
        raise ValueError("Invalid lead-hours or valid-times array")
    if (not isinstance(chunk_shape, list) or len(chunk_shape) != 2 or chunk_shape != [chunk_shape[0], len(leads)]
            or type(chunk_shape[0]) is not int or not 1 <= chunk_shape[0] <= length):
        raise ValueError("Invalid chunk geometry")
    if manifest.get("compression") != "blosc-zstd-shuffle-level3":
        raise ValueError("Unsupported store compression contract")
    if len(manifest.get("source_leads", [])) != len(leads) or not isinstance(manifest.get("source_leads"), list):
        raise ValueError("Invalid per-lead provenance")
    epoch_np = np.datetime64("1970-01-01T00:00:00", "m")
    reference_minute = network.get("reference_minutes")
    if type(reference_minute) is not int:
        raise ValueError("Invalid reference time")
    for hour, minute, row in zip(leads, times, manifest["source_leads"], strict=True):
        if not isinstance(row, dict) or row.get("lead_hour") != hour or row.get("valid_minutes") != minute:
            raise ValueError("Per-lead time/provenance mismatch")
        config.filename(hour)
        config.validate_timestamps(hour, epoch_np + np.timedelta64(minute, "m"),
                                   epoch_np + np.timedelta64(reference_minute, "m"))
    ids = np.load(folder / "feature_ids.npy", mmap_mode="r", allow_pickle=False)
    if ids.ndim != 1 or ids.size != length or ids.dtype != np.dtype("int64"):
        raise ValueError("Feature ID vector shape/dtype mismatch")
    if np.any(ids <= 0):
        raise ValueError("Feature ID vector contains invalid values")
    normalized = ids.astype("<i8", copy=False)
    if hashlib.sha256(normalized.tobytes(order="C")).hexdigest() != manifest["ordered_feature_sha256"]:
        raise ValueError("Feature ID vector SHA-256 mismatch")
    import zarr
    flow = zarr.open_array(str(folder / "raw_flow.zarr"), mode="r")
    if tuple(flow.shape) != (length, len(leads)) or np.dtype(flow.dtype) != np.dtype("int32"):
        raise ValueError("Zarr array shape/dtype mismatch")
    if tuple(flow.chunks) != tuple(chunk_shape):
        raise ValueError("Zarr chunk geometry mismatch")
    store = VerifiedNWMStore(folder, manifest, ids, flow)
    if verify_full_matrix:
        digest = hashlib.sha256()
        missing = zero = 0
        for start in range(0, length, block_rows):
            block = np.asarray(flow[start:start + block_rows, :], dtype=np.int32)
            if block.shape != (min(block_rows, length - start), len(leads)):
                raise ValueError("Unexpected full verification block shape")
            digest.update(block.tobytes(order="C"))
            missing += int(np.count_nonzero(block == fill))
            zero += int(np.count_nonzero(block == 0))
        if (digest.hexdigest() != manifest["matrix_sha256"] or
                missing != manifest.get("missing_count") or zero != manifest.get("valid_zero_count")):
            raise ValueError("Full raw matrix checksum or missing/zero counts mismatch")
    return store
