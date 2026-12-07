"""Offline audit of operational no-DA sources against a retrospective network.

This module reads an existing native NetCDF file, never downloads data and
never writes a Zarr store. It inspects source metadata and feature IDs without
loading streamflow values. A supplied URL or generation is recorded as a
caller assertion: this offline audit cannot establish remote provenance.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np

from streamflow_getter.nwm_bulk import _sha256_file
from streamflow_getter.nwm_bulk_contract import (
    NativeChannelContract,
    inspect_native_channel_dataset,
)
from streamflow_getter.operational_nwm import (
    ForecastConfig,
    resolve_operational_source,
)
from streamflow_getter.operational_versions import (
    forecast_initialization_utc,
    resolve_operational_nwm_version,
)

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_GENERATION = re.compile(r"[1-9][0-9]*\Z")
_RETROSPECTIVE_ENCODING = {
    "raw_dtype": "int32",
    "units": "m3 s-1",
    "missing_value": -999900,
    "scale_dtype": "float32",
    "scale_bits_hex": "0ad7233c",
    "offset_dtype": "float32",
    "offset_bits_hex": "00000000",
}


@dataclass(frozen=True)
class FeatureAlignmentSummary:
    """JSON-compatible identity and coverage results, without an index array."""

    source_feature_count: int
    reference_feature_count: int
    source_ordered_sha256: str
    reference_ordered_sha256: str
    identical_order: bool
    missing_reference_ids: tuple[int, ...]
    extra_source_ids: tuple[int, ...]


@dataclass(frozen=True)
class FeatureAlignment:
    """Map each reference position to a source position, or -1 if absent.

    ``source_indices`` is a read-only int64 array. It is kept outside the
    audit report so JSON reports do not contain millions of index entries.
    Missing IDs retain reference order; extra IDs retain source order.
    """

    summary: FeatureAlignmentSummary
    source_indices: np.ndarray


@dataclass(frozen=True)
class NoDASourceAudit:
    """Local evidence; ``dataclasses.asdict`` is JSON serializable.

    ``coverage_ready_for_projection`` means the source covers the supplied
    reference IDs and has the exact retrospective raw encoding. It does not
    assert homogeneous model physics, verified remote identity, or complete
    historical coverage. Source IDs establish index identity, not unchanged
    geometry or routing between model versions.
    """

    schema: int
    path: str
    size_bytes: int
    sha256: str
    expected_sha256_supplied: bool
    source_product: str
    source_model_configuration: str
    model_output_type: str
    expected_source_url: str
    supplied_source_identity: dict[str, str | None] | None
    source_identity_status: str
    remote_identity_verified: bool
    scheduled_operational_version: str | None
    reported_nwm_version: str
    reported_code_version: str | None
    version_discrepancy: bool | None
    reported_model_initialization_time: str | None
    nominal_cycle_utc: str
    valid_time_utc: str
    reference_time_utc: str
    reference_to_valid_minutes: int
    contract: NativeChannelContract
    feature_alignment: FeatureAlignmentSummary
    encoding_matches_reference: bool
    encoding_mismatches: tuple[str, ...]
    coverage_ready_for_projection: bool


def _feature_ids(values, label: str) -> np.ndarray:
    ids = np.asarray(values)
    if (
        ids.ndim != 1
        or ids.size == 0
        or ids.dtype.kind not in "iu"
        or ids.dtype.itemsize > 8
    ):
        raise ValueError(f"{label} must be a nonempty 1D integer ID array <=64 bits")
    if np.any(ids <= 0):
        raise ValueError(f"{label} must contain positive IDs")
    if ids.dtype.kind == "u" and int(ids.max()) > np.iinfo(np.int64).max:
        raise ValueError(f"{label} exceeds signed int64 range")
    normalized = ids.astype("<i8", copy=True)
    if (
        not np.all(normalized[1:] > normalized[:-1])
        and np.unique(normalized).size != normalized.size
    ):
        raise ValueError(f"{label} must contain unique IDs")
    return normalized


def _ordered_hash(ids: np.ndarray) -> str:
    import hashlib

    return hashlib.sha256(ids.tobytes(order="C")).hexdigest()


def plan_feature_alignment(source_ids, reference_ids) -> FeatureAlignment:
    """Match exact IDs without positional assumptions, filling missing indices -1.

    Both arrays must be nonempty, positive, unique integer IDs representable
    as signed int64. Inputs are copied and are never mutated.
    """
    source = _feature_ids(source_ids, "source_ids")
    reference = _feature_ids(reference_ids, "reference_ids")
    order = np.argsort(source)
    sorted_source = source[order]
    positions = np.searchsorted(sorted_source, reference)
    present = positions < source.size
    present[present] = sorted_source[positions[present]] == reference[present]
    indices = np.full(reference.size, -1, dtype=np.int64)
    indices[present] = order[positions[present]]
    used = np.zeros(source.size, dtype=bool)
    used[indices[present]] = True
    indices.setflags(write=False)
    summary = FeatureAlignmentSummary(
        source_feature_count=int(source.size),
        reference_feature_count=int(reference.size),
        source_ordered_sha256=_ordered_hash(source),
        reference_ordered_sha256=_ordered_hash(reference),
        identical_order=bool(np.array_equal(source, reference)),
        missing_reference_ids=tuple(int(x) for x in reference[~present]),
        extra_source_ids=tuple(int(x) for x in source[~used]),
    )
    return FeatureAlignment(summary=summary, source_indices=indices)


def project_raw_streamflow(raw, alignment: FeatureAlignment) -> np.ndarray:
    """Project one already-loaded raw vector, preserving int32 zeros and fills.

    The caller must provide values in the same source order used to build the
    alignment. This function performs no I/O and does not decode CF packing.
    Every reference ID must be present; missing IDs are never zero-filled or
    accidentally mapped to the source's final element through index -1.
    """
    if not isinstance(alignment, FeatureAlignment):
        raise TypeError("alignment must be a FeatureAlignment")
    values = np.asarray(raw)
    if values.ndim != 1 or values.dtype != np.dtype("int32"):
        raise ValueError("raw must be a 1D native int32 streamflow array")
    if values.size != alignment.summary.source_feature_count:
        raise ValueError("raw length differs from the alignment source feature count")
    if alignment.summary.missing_reference_ids:
        raise ValueError("Cannot project with missing reference IDs")
    indices = alignment.source_indices
    if (
        indices.ndim != 1
        or indices.size != alignment.summary.reference_feature_count
        or indices.dtype != np.dtype("int64")
        or np.any(indices < 0)
        or np.any(indices >= values.size)
    ):
        raise ValueError("Invalid source indices in alignment")
    if (
        not np.all(indices[1:] > indices[:-1])
        and np.unique(indices).size != indices.size
    ):
        raise ValueError("Duplicate source indices in alignment")
    return values[indices]


def _validated_source_identity(config, source_url, generation):
    if not isinstance(config, ForecastConfig):
        raise TypeError("config must be a ForecastConfig")
    if config.product != "analysis_assim_no_da":
        raise ValueError("Only analysis_assim_no_da tm00 is supported")
    source = resolve_operational_source(config, 0)
    if source["source_product"] != "analysis_assim_no_da" or source["lead_hour"] != 0:
        raise ValueError("Resolved source is not an analysis_assim_no_da tm00 source")
    if generation is not None and (
        not isinstance(generation, str) or not _GENERATION.fullmatch(generation)
    ):
        raise ValueError("generation must be a positive decimal GCS generation string")
    expected = source["native_url"]
    pinned = _generation_from_url(source_url, expected)
    if pinned is not None and generation is not None and pinned != generation:
        raise ValueError("Pinned URL generation disagrees with supplied generation")
    supplied = None
    if source_url is not None or generation is not None:
        supplied = {"url": source_url, "generation": pinned or generation}
    return expected, supplied


def _generation_from_url(source_url, expected: str) -> str | None:
    if source_url is None or source_url == expected:
        return None
    if not isinstance(source_url, str):
        raise ValueError("source_url must exactly match the resolved native URL")
    parts = urlsplit(source_url)
    query_prefix = "generation="
    if (
        parts.fragment
        or not parts.query.startswith(query_prefix)
        or source_url.split("?", 1)[0] != expected
    ):
        raise ValueError("source_url must exactly match the resolved native URL")
    value = parts.query.removeprefix(query_prefix)
    if (
        not _GENERATION.fullmatch(value)
        or source_url != f"{expected}?generation={value}"
    ):
        raise ValueError(
            "source_url only accepts one literal generation query parameter"
        )
    return value


def _optional_text(attrs, name: str) -> str | None:
    value = attrs.get(name)
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise ValueError(f"Invalid source text attribute: {name}")
    return value


def _utc_minutes(value: int) -> str:
    stamp = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(minutes=value)
    return stamp.isoformat().replace("+00:00", "Z")


def _read_source(path: Path, config: ForecastConfig, reference_ids):
    import xarray as xr

    with xr.open_dataset(
        path,
        engine="h5netcdf",
        decode_cf=False,
        mask_and_scale=False,
        cache=False,
    ) as ds:
        contract = inspect_native_channel_dataset(ds)
        if ds.attrs.get("model_configuration") != "analysis_and_assimilation":
            raise ValueError("Unexpected native analysis model_configuration")
        if ds.attrs.get("model_output_type") != "channel_rt":
            raise ValueError("Expected native channel_rt output")
        epoch = np.datetime64("1970-01-01T00:00:00", "m")
        config.validate_analysis_timestamps(
            epoch + np.timedelta64(contract.valid_minutes, "m"),
            epoch + np.timedelta64(contract.reference_minutes, "m"),
        )
        alignment = plan_feature_alignment(ds.feature_id.values, reference_ids)
        if alignment.summary.source_ordered_sha256 != contract.ordered_feature_sha256:
            raise ValueError("Source feature IDs changed during the audit")
        metadata = {
            key: _optional_text(ds.attrs, key)
            for key in (
                "code_version",
                "model_initialization_time",
                "model_configuration",
                "model_output_type",
            )
        }
    return contract, alignment.summary, metadata


def audit_no_da_source(
    path: str | Path,
    config: ForecastConfig,
    reference_feature_ids,
    *,
    expected_sha256: str | None = None,
    source_url: str | None = None,
    generation: str | None = None,
) -> NoDASourceAudit:
    """Audit local no-DA metadata and network coverage; never claim HTTP proof.

    A supplied expected SHA-256 is checked against local bytes. A supplied URL
    must exactly identify the resolved no-DA file, optionally with a literal
    ``?generation=N`` suffix. These caller-supplied assertions do not establish
    that the bytes were fetched from NOAA. The generic native configuration
    attribute cannot independently distinguish assimilated from no-DA output.

    Model-version discrepancies are reported literally, not aliased or hidden.
    Compatible but different CF encoding is reported as not projection-ready.
    No source streamflow values are loaded, decoded, or modified.
    """
    expected_url, supplied = _validated_source_identity(config, source_url, generation)
    reference = _feature_ids(reference_feature_ids, "reference_feature_ids")
    if expected_sha256 is not None and (
        not isinstance(expected_sha256, str) or not _SHA256.fullmatch(expected_sha256)
    ):
        raise ValueError("expected_sha256 must be a lowercase 64-character SHA-256")
    local = Path(path).expanduser()
    if local.is_symlink() or not local.is_file():
        raise ValueError("Source must be an existing regular non-symlink file")
    before = local.stat()
    digest = _sha256_file(local)
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError("Local source SHA-256 disagrees with supplied expected hash")
    contract, alignment, metadata = _read_source(local, config, reference)
    after = local.stat()
    if (
        local.is_symlink()
        or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
        != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
        or _sha256_file(local) != digest
    ):
        raise ValueError("Local source changed during the audit")
    mismatches = tuple(
        key
        for key, expected in _RETROSPECTIVE_ENCODING.items()
        if getattr(contract, key) != expected
    )
    scheduled = resolve_operational_nwm_version(config)
    discrepancy = (
        None
        if scheduled is None
        else contract.nwm_version.removeprefix("v") != scheduled
    )
    return NoDASourceAudit(
        schema=1,
        path=str(local.absolute()),
        size_bytes=int(after.st_size),
        sha256=digest,
        expected_sha256_supplied=expected_sha256 is not None,
        source_product="analysis_assim_no_da",
        source_model_configuration=metadata["model_configuration"],
        model_output_type=metadata["model_output_type"],
        expected_source_url=expected_url,
        supplied_source_identity=supplied,
        source_identity_status="unbound_local",
        remote_identity_verified=False,
        scheduled_operational_version=scheduled,
        reported_nwm_version=contract.nwm_version,
        reported_code_version=metadata["code_version"],
        version_discrepancy=discrepancy,
        reported_model_initialization_time=metadata["model_initialization_time"],
        nominal_cycle_utc=forecast_initialization_utc(config)
        .isoformat()
        .replace("+00:00", "Z"),
        valid_time_utc=_utc_minutes(contract.valid_minutes),
        reference_time_utc=_utc_minutes(contract.reference_minutes),
        reference_to_valid_minutes=contract.lead_minutes,
        contract=contract,
        feature_alignment=alignment,
        encoding_matches_reference=not mismatches,
        encoding_mismatches=mismatches,
        coverage_ready_for_projection=not mismatches
        and not alignment.missing_reference_ids,
    )
