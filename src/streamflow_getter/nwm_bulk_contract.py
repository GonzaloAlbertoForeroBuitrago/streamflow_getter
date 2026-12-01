"""Source-independent, offline scientific contracts for native NWM channel_rt.

G1 scope: validate a *single decoded_cf=False, mask_and_scale=False* xarray
Dataset and compatibility of observed leads. No remote I/O, storage format or
public bulk acquisition API is chosen here.

The record returned here is intentionally small. It does not store national
streamflow arrays or replace existing reach-selective readers.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from collections.abc import Sequence

import numpy as np


_MINUTE_UNITS = "minutes since 1970-01-01 00:00:00 UTC"


@dataclass(frozen=True)
class NativeChannelContract:
    """Immutable identity/encoding metadata for exactly one NWM channel lead."""

    feature_count: int
    ordered_feature_sha256: str
    nwm_version: str
    units: str
    raw_dtype: str
    missing_value: int
    scale_dtype: str
    scale_bits_hex: str
    offset_dtype: str
    offset_bits_hex: str
    reference_minutes: int
    valid_minutes: int

    @property
    def lead_minutes(self) -> int:
        return self.valid_minutes - self.reference_minutes


def _one_integer_minutes(ds, name: str) -> int:
    if name not in ds:
        raise ValueError(f"Missing {name} coordinate")
    coord = ds[name]
    if tuple(coord.dims) != (name,) or coord.size != 1:
        raise ValueError(f"{name} must be a one-element coordinate")
    if coord.attrs.get("units") != _MINUTE_UNITS:
        raise ValueError(f"Unsupported UTC encoding for {name}")
    values = np.asarray(coord.values)
    if values.dtype.kind not in "iu":
        raise ValueError(f"{name} must contain raw integer UTC minutes")
    return int(values[0])


def _float_scalar_bits(value: object, name: str) -> tuple[str, str]:
    data = np.asarray(value)
    if data.ndim != 0 or data.dtype.kind != "f" or data.dtype.itemsize not in (4, 8):
        raise ValueError(f"{name} must be an unmodified float32/float64 scalar")
    # Normalized little-endian bits preserve the source float32 versus float64
    # identity, without losing precision through a Python float conversion.
    little_endian = data.astype(f"<f{data.dtype.itemsize}", copy=False)
    return f"float{data.dtype.itemsize * 8}", little_endian.tobytes().hex()


def inspect_native_channel_dataset(ds) -> NativeChannelContract:
    """Inspect raw NWM data without decoding or exporting the whole flow array.

    Caller MUST open source using ``decode_cf=False, mask_and_scale=False``.
    Only ``feature_id`` is loaded to verify identity; the streamflow values
    are not materialized here. Intended first for L0/L1 NWM 3.0 fixtures.
    """
    if "feature_id" not in ds or "streamflow" not in ds:
        raise ValueError("Native channel dataset requires feature_id and streamflow")
    feature = ds["feature_id"]
    flow = ds["streamflow"]
    if tuple(feature.dims) != ("feature_id",) or tuple(flow.dims) != ("feature_id",):
        raise ValueError("feature_id and streamflow must be aligned 1D reach vectors")
    if feature.dtype.kind not in "iu" or feature.dtype.itemsize > 8:
        raise ValueError("feature_id must be a signed/unsigned integer <= 64 bits")
    if flow.dtype != np.dtype("int32"):
        raise ValueError("Expected native int32 streamflow; CF-decoded arrays are not raw")

    ids = np.asarray(feature.values)
    if ids.size == 0 or np.any(ids <= 0) or np.unique(ids).size != ids.size:
        raise ValueError("feature_id must be nonempty, positive and unique")
    # Normalize signed storage to portable little-endian int64 for the
    # scientific ordered-ID fingerprint. The original dtype remains in ds.
    if ids.dtype.kind == "u" and int(ids.max()) > np.iinfo(np.int64).max:
        raise ValueError("feature_id exceeds signed int64 range")
    normalized_ids = ids.astype("<i8", copy=False)
    network_hash = hashlib.sha256(normalized_ids.tobytes(order="C")).hexdigest()

    attrs = flow.attrs
    for key in ("_FillValue", "missing_value", "scale_factor", "add_offset", "units"):
        if key not in attrs:
            raise ValueError(f"Missing native streamflow attribute: {key}")
    fill = attrs["_FillValue"]
    missing = attrs["missing_value"]
    if (np.asarray(fill).ndim != 0 or np.asarray(missing).ndim != 0
            or np.asarray(fill).dtype.kind not in "iu"
            or np.asarray(missing).dtype.kind not in "iu"):
        raise ValueError("Fill and missing value must be integer scalars")
    if int(fill) != int(missing):
        raise ValueError("Conflicting fill and missing values")
    if not np.iinfo(np.int32).min <= int(fill) <= np.iinfo(np.int32).max:
        raise ValueError("Fill value does not fit native int32")
    scale_dtype, scale_hex = _float_scalar_bits(attrs["scale_factor"], "scale_factor")
    offset_dtype, offset_hex = _float_scalar_bits(attrs["add_offset"], "add_offset")
    if not np.isfinite(attrs["scale_factor"]) or not np.isfinite(attrs["add_offset"]):
        raise ValueError("Nonfinite scale/offset metadata")
    if attrs["units"] != "m3 s-1":
        raise ValueError("Unsupported streamflow units")

    version = ds.attrs.get("NWM_version_number")
    if not isinstance(version, str) or not version.strip():
        raise ValueError("Missing NWM version provenance")
    reference = _one_integer_minutes(ds, "reference_time")
    valid = _one_integer_minutes(ds, "time")
    if valid < reference:
        raise ValueError("Forecast valid time precedes reference time")

    return NativeChannelContract(
        feature_count=int(ids.size),
        ordered_feature_sha256=network_hash,
        nwm_version=version,
        units=attrs["units"],
        raw_dtype=str(flow.dtype),
        missing_value=int(fill),
        scale_dtype=scale_dtype,
        scale_bits_hex=scale_hex,
        offset_dtype=offset_dtype,
        offset_bits_hex=offset_hex,
        reference_minutes=reference,
        valid_minutes=valid,
    )


def validate_same_cycle(contracts: Sequence[NativeChannelContract], leads: Sequence[int]) -> None:
    """Require identical network/encoding and expected lead hours in one cycle."""
    if not contracts or len(contracts) != len(leads):
        raise ValueError("Must provide one contract per expected lead")
    expected = list(leads)
    if any(isinstance(h, (bool, np.bool_)) or not isinstance(h, (int, np.integer)) or int(h) < 1 for h in expected):
        raise ValueError("Lead hours must be positive integers")
    if len(set(int(h) for h in expected)) != len(expected):
        raise ValueError("Duplicate lead hours")

    baseline = contracts[0]
    identity = (
        "feature_count", "ordered_feature_sha256", "nwm_version", "units",
        "raw_dtype", "missing_value", "scale_dtype", "scale_bits_hex",
        "offset_dtype", "offset_bits_hex", "reference_minutes",
    )
    for i, (contract, hour) in enumerate(zip(contracts, expected, strict=True)):
        for key in identity:
            if getattr(contract, key) != getattr(baseline, key):
                raise ValueError(f"Incompatible cycle {key} at item {i}")
        if contract.lead_minutes != int(hour) * 60:
            raise ValueError(f"Incorrect UTC valid/reference offset for f{int(hour):03d}")


def decode_raw_streamflow(raw: np.ndarray, *, fill_value: int, scale_factor: np.floating, add_offset: np.floating) -> np.ndarray:
    """Explicit physical-unit view. Preserve source raw integers separately.

    Matches the observed NWM v3.0 float32 CF scale by promoting raw values and
    the *actual* float32 scale to float64 before arithmetic. Not a replacement
    for cross-checking full arrays against xarray's CF decoder in E0.
    """
    values = np.asarray(raw)
    if values.dtype != np.dtype("int32"):
        raise ValueError("Expected raw int32 streamflow")
    if not isinstance(scale_factor, np.floating) or not isinstance(add_offset, np.floating):
        raise ValueError("Retain source NumPy scalar scale/offset dtype")
    decoded = values.astype(np.float64) * np.float64(scale_factor) + np.float64(add_offset)
    decoded[values == fill_value] = np.nan
    return decoded
