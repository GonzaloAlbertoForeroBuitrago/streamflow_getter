"""G5b: strict, read-only USGS gage queries against a verified G5 NWM store.

A *known* matching RouteLink crosswalk is required. Unlike the legacy reach
resolver, an unknown crosswalk classification is not sufficient for G5b.
No HTTP access, crosswalk rewriting, ID padding, or alteration of G5 readers.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
import numbers
import re

import numpy as np


_VERSION = re.compile(r"v?(\d+\.\d+)\Z")


@dataclass(frozen=True)
class GageQueryResult:
    """Exact USGS requested order and their resolved NWM reach series."""

    gage_ids: tuple[str, ...]
    feature_ids: tuple[int, ...]
    lead_hours: tuple[int, ...]
    valid_times_utc: tuple[str, ...]
    values: np.ndarray
    raw: bool
    units: str
    missing_value: int
    routelink_version: str
    crosswalk_sha256: str
    ordered_feature_sha256: str


def _requested_gages(gage_ids: Any) -> tuple[str, ...]:
    """Accept only literal identifiers; do not drop leading zeroes or pad."""
    if isinstance(gage_ids, (str, bytes)):
        raise ValueError("gage_ids must be a nonempty list/iterable of strings, not one string")
    try:
        requested = tuple(gage_ids)
    except TypeError as exc:
        raise ValueError("gage_ids must be a nonempty iterable of strings") from exc
    if not requested or any(type(gage) is not str or not gage or gage != gage.strip()
                            for gage in requested):
        raise ValueError("gage_ids must contain nonempty exact strings (no added whitespace)")
    if len(set(requested)) != len(requested):
        raise ValueError("Duplicate USGS gage IDs")
    return requested


def _expected_store_version(store: Any) -> str:
    manifest = store.manifest
    if not isinstance(manifest, dict):
        raise ValueError("Expected a verified G5 store manifest")
    network = manifest.get("network")
    simulation = manifest.get("simulation")
    if not isinstance(network, dict) or not isinstance(simulation, dict):
        raise ValueError("Verified store is missing network/simulation metadata")
    native = network.get("nwm_version")
    if not isinstance(native, str) or _VERSION.fullmatch(native) is None:
        raise ValueError("Missing or invalid store NWM version")
    version = _VERSION.fullmatch(native).group(1)
    if simulation.get("expected_nwm_version") != version:
        raise ValueError("Store simulation and network NWM versions disagree")
    return version


class VerifiedNWMGageStore:
    """Query USGS stations via an already classified RouteLink crosswalk."""

    def __init__(self, store: Any, index: dict[str, int], provenance: dict[str, Any]):
        version = _expected_store_version(store)
        from streamflow_getter import reach_resolution as rr

        if not isinstance(index, dict) or not isinstance(provenance, dict):
            raise ValueError("Expected validated RouteLink index and provenance")
        # Reclassify the actual index: a passed-in or stored metadata label must
        # not be allowed to override the content-derived crosswalk fingerprint.
        classified = rr.classify_gage_index_version(index)
        if (not isinstance(classified, dict)
                or classified.get("crosswalk_sha256") != provenance.get("crosswalk_sha256")
                or classified.get("network_version") != provenance.get("network_version")
                or classified.get("gage_count") != len(index)
                or provenance.get("gage_count") != len(index)):
            raise ValueError("RouteLink provenance does not match the actual crosswalk content")
        routelink_version = classified["network_version"]
        if routelink_version is None:
            raise ValueError(
                "Unclassified RouteLink crosswalk: refusing USGS queries against "
                f"NWM {version}; obtain a verified matching RouteLink asset"
            )
        compatibility = rr.validate_routelink_compatibility([version], routelink_version)
        if compatibility != "compatible":
            raise ValueError(f"RouteLink compatibility not verified: {compatibility}")
        self.store = store
        self._index = index.copy()
        self.provenance = classified.copy()
        self.routelink_version = routelink_version
        self.crosswalk_sha256 = classified["crosswalk_sha256"]
        self.ordered_feature_sha256 = store.manifest["ordered_feature_sha256"]
        self.gage_count = len(self._index)

    def list_gages(self, *, limit: int | None = 100) -> tuple[str, ...]:
        """List exact available gage IDs for discovery (no zero padding)."""
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError("limit must be a positive integer or None")
        return tuple(sorted(self._index))[:limit]

    def _resolve(self, gage_ids: Any) -> tuple[tuple[str, ...], tuple[int, ...]]:
        from streamflow_getter.reach_resolution import resolve_gages
        gages = _requested_gages(gage_ids)
        mapping = resolve_gages(list(gages), self._index)
        # Do not depend on another dictionary's output order.
        features = tuple(mapping[gage] for gage in gages)
        if any(isinstance(feature, bool) or not isinstance(feature, numbers.Integral)
               or int(feature) <= 0 for feature in features):
            raise ValueError("RouteLink returned invalid feature IDs")
        if len(set(features)) != len(features):
            raise ValueError("Ambiguous USGS-to-reach selection: two gages map to one feature ID")
        return gages, tuple(int(feature) for feature in features)

    def _adapt(self, gages: tuple[str, ...], expected_features: tuple[int, ...], result: Any) -> GageQueryResult:
        if tuple(result.feature_ids) != expected_features:
            raise ValueError("Reach query result does not match mapped USGS feature IDs")
        return GageQueryResult(
            gage_ids=gages,
            feature_ids=result.feature_ids,
            lead_hours=result.lead_hours,
            valid_times_utc=result.valid_times_utc,
            values=result.values,
            raw=result.raw,
            units=result.units,
            missing_value=result.missing_value,
            routelink_version=self.routelink_version,
            crosswalk_sha256=self.crosswalk_sha256,
            ordered_feature_sha256=self.ordered_feature_sha256,
        )

    def get_gages(self, gage_ids: Any, *, lead_hours: Any = None, raw: bool = False) -> GageQueryResult:
        """Read specified gages in requested order, preserving G5 CF behavior."""
        gages, features = self._resolve(gage_ids)
        return self._adapt(gages, features, self.store.get_reaches(features, lead_hours=lead_hours, raw=raw))

    def get_gage_window(self, gage_ids: Any, start_utc: Any, end_utc: Any,
                        *, raw: bool = False) -> GageQueryResult:
        """Read a half-open UTC interval from exactly one forecast cycle."""
        gages, features = self._resolve(gage_ids)
        return self._adapt(gages, features, self.store.get_window(features, start_utc, end_utc, raw=raw))


def open_verified_nwm_gage_store(
    store_path: str | Path,
    routelink_path: str | Path,
    *,
    engine: str | None = None,
    verify_full_matrix: bool = False,
) -> VerifiedNWMGageStore:
    """Open G5 store and a version-qualified RouteLink crosswalk, no writes.

    Network version is established by canonical content hash, not filename.
    A known incompatible or unclassified RouteLink dataset raises ValueError.
    The G5 reach reader subsequently rejects any USGS mapping whose feature ID
    is absent from the verified store.
    """
    path = Path(routelink_path).expanduser()
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"RouteLink must be a regular non-symlink file: {path}")
    if type(verify_full_matrix) is not bool:
        raise ValueError("verify_full_matrix must be boolean")
    from streamflow_getter.nwm_bulk_query import open_verified_nwm_store
    from streamflow_getter.reach_resolution import load_gage_index_with_provenance

    store = open_verified_nwm_store(store_path, verify_full_matrix=verify_full_matrix)
    index, provenance = load_gage_index_with_provenance(path, engine=engine)
    return VerifiedNWMGageStore(store, index, provenance)
