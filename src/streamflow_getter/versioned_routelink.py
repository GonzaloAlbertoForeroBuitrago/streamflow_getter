"""Explicit, version-aware USGS -> NWM RouteLink crosswalk selection.

No network requests. Model-version compatibility is not a validation of
Hydrofabric geometry, catchment boundaries, or simulated discharge.

Sources are pinned to previously audited SHA-256 digests. The audit must be
created from trusted, manually checked source material; a hash alone does not
authenticate the publisher or establish an NWM release date.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import tarfile
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TextIO

_AUDIT_SCHEMA = "streamflow_getter.routelink_inventory_audit.v1"
_DIGEST_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
_VERSION_PATTERN = re.compile(r"(?<!\d)(\d+\.\d+)(?:\.\d+)?(?!\d)")
_SITE_PATTERN = re.compile(r"[0-9]{7,15}\Z")


def _site_id(value: object) -> str:
    if not isinstance(value, str):
        value = str(value)
    value = value.strip().removeprefix("USGS-")
    if not _SITE_PATTERN.fullmatch(value):
        raise ValueError(f"Invalid USGS gage ID: {value!r}")
    return value.zfill(8) if len(value) <= 8 else value


def _version(value: object) -> str | None:
    if value is None:
        return None
    match = _VERSION_PATTERN.search(str(value))
    return match.group(1) if match else None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _add(mapping: dict[str, set[int]], site: object, reach: object) -> None:
    try:
        gage = _site_id(site)
        feature_id = int(str(reach).strip())
    except (TypeError, ValueError, OverflowError):
        return
    if feature_id > 0:
        mapping[gage].add(feature_id)


def _csv_rows(stream: TextIO):
    """Omit comments, retaining embedded version evidence when available."""
    embedded = []

    def lines():
        for line in stream:
            if not line.strip():
                continue
            if line.lstrip().startswith("#"):
                if "version" in line.lower():
                    found = _version(line)
                    if found is not None:
                        embedded.append(found)
                continue
            yield line

    reader = csv.DictReader(lines())
    fields = set(reader.fieldnames or ())
    required = {"nwm_feature_id", "usgs_site_code"}
    if not required.issubset(fields):
        raise ValueError(f"RouteLink CSV must contain {sorted(required)}")
    return reader, embedded


def _read_csv(stream: TextIO) -> tuple[dict[str, set[int]], str | None]:
    reader, embedded = _csv_rows(stream)
    mapping: dict[str, set[int]] = defaultdict(set)
    for row in reader:
        _add(mapping, row.get("usgs_site_code"), row.get("nwm_feature_id"))
    if not mapping:
        raise ValueError("No valid USGS crosswalk entries in RouteLink CSV")
    if len(set(embedded)) > 1:
        raise ValueError("Conflicting version declarations in RouteLink CSV")
    return dict(mapping), embedded[0] if embedded else None


def _read_archive(path: Path) -> tuple[dict[str, set[int]], str | None]:
    """Read only CONUS CSV; never extract untrusted TAR paths onto disk."""
    with tarfile.open(path, "r:*") as archive:
        members = [
            member
            for member in archive.getmembers()
            if member.isfile() and Path(member.name).name == "RouteLink_CONUS.csv"
        ]
        if len(members) != 1:
            raise ValueError(
                "RouteLink TAR must contain exactly one RouteLink_CONUS.csv"
            )
        binary = archive.extractfile(members[0])
        if binary is None:
            raise ValueError("Cannot read CONUS RouteLink CSV from TAR")
        with (
            binary,
            io.TextIOWrapper(binary, encoding="utf-8-sig", newline="") as stream,
        ):
            return _read_csv(stream)


def _read_netcdf(path: Path) -> tuple[dict[str, set[int]], str | None]:
    """Reuse the package's established, provenance-aware NetCDF loader."""
    from streamflow_getter.reach_resolution import load_gage_index_with_provenance

    index, provenance = load_gage_index_with_provenance(path, engine="h5netcdf")
    mapping: dict[str, set[int]] = defaultdict(set)
    for site, feature in index.items():
        _add(mapping, site, feature)
    if not mapping:
        raise ValueError("NetCDF RouteLink has no valid USGS associations")
    return dict(mapping), _version(provenance.get("network_version"))


def _read_source(path: Path) -> tuple[dict[str, set[int]], str | None]:
    name = path.name.lower()
    if name.endswith((".tar.gz", ".tgz", ".tar")):
        return _read_archive(path)
    if name.endswith(".csv"):
        with path.open(encoding="utf-8-sig", newline="") as source:
            return _read_csv(source)
    if name.endswith(".nc"):
        return _read_netcdf(path)
    raise ValueError("RouteLink source must be .nc, .csv, .tar or .tar.gz")


@dataclass(frozen=True)
class RouteLinkSource:
    """Source declaration and its expected audit fingerprint."""

    version: str
    path: Path
    sha256: str
    reference_url: str | None = None

    def __post_init__(self) -> None:
        if _version(self.version) != self.version:
            raise ValueError(f"Expected major.minor NWM version, got {self.version!r}")
        if not _DIGEST_PATTERN.fullmatch(self.sha256):
            raise ValueError(
                "RouteLink source requires an audited 64-character SHA-256"
            )


@dataclass(frozen=True)
class ReachSelection:
    """A crosswalk selection, not a claim of hydrologic equivalence."""

    gage_id: str
    nwm_version: str
    feature_id: int | None
    routelink_version: str | None
    selection_method: str
    version_matched: bool
    source_sha256: str | None
    source_path: str | None
    candidate_ids_by_version: dict[str, tuple[int, ...]]
    warnings: tuple[str, ...]

    def to_dict(self) -> dict:
        """Return JSON-compatible selection metadata."""
        return asdict(self)


class VersionedRouteLinkResolver:
    """Resolve station IDs using pinned RouteLinks, once loaded per study."""

    def __init__(self, sources: list[RouteLinkSource]):
        if not sources:
            raise ValueError("At least one RouteLink source is required")
        if len({source.version for source in sources}) != len(sources):
            raise ValueError("Only one RouteLink source is permitted per NWM version")
        self._maps: dict[str, dict[str, frozenset[int]]] = {}
        self.provenance: dict[str, dict] = {}
        seen_hashes: set[str] = set()
        for source in sources:
            if source.sha256 in seen_hashes:
                raise ValueError(
                    "Cannot register the same RouteLink under two versions"
                )
            seen_hashes.add(source.sha256)
            self._register(source)

    @classmethod
    def from_audit_manifest(cls, path: str | Path) -> VersionedRouteLinkResolver:
        """Load a legacy station audit or a portable source-only manifest.

        Neither file type establishes outlet/geometry equivalence, and a
        declared-only release is explicitly recorded as such in provenance.
        """
        audit_file = Path(path).expanduser().resolve(strict=True)
        payload = json.loads(audit_file.read_text(encoding="utf-8"))
        allowed = {
            _AUDIT_SCHEMA,
            "streamflow_getter.routelink_sources.v1",
        }
        if payload.get("schema") not in allowed:
            raise ValueError("Unsupported RouteLink manifest schema")
        sources = []
        for label, version in (("route30", "3.0"), ("route31", "3.1")):
            item = payload["sources"][label]
            if item.get("expected_network_version") != version:
                raise ValueError(
                    f"RouteLink source {label} has incorrect version label"
                )
            integrity = item["file_integrity"]
            local = Path(item["path"]).expanduser()
            if payload["schema"] == "streamflow_getter.routelink_sources.v1" and (
                local.is_absolute()
                or not (audit_file.parent / local)
                .resolve()
                .is_relative_to(audit_file.parent)
            ):
                raise ValueError(
                    "Portable RouteLink source path leaves its manifest folder"
                )
            if not local.is_absolute():
                local = audit_file.parent / local
            sources.append(
                RouteLinkSource(
                    version=version,
                    path=local,
                    sha256=integrity["sha256"],
                )
            )
        return cls(sources)

    def _register(self, source: RouteLinkSource) -> None:
        path = source.path.expanduser().resolve(strict=True)
        if not path.is_file():
            raise FileNotFoundError(f"RouteLink is not a file: {path}")
        actual_sha = _sha256(path)
        if actual_sha != source.sha256:
            raise ValueError(f"RouteLink {source.version} SHA-256 differs from audit")
        mapping, embedded_version = _read_source(path)
        if embedded_version is not None and embedded_version != source.version:
            raise ValueError("Embedded RouteLink version differs from declared version")
        self._maps[source.version] = {
            gage: frozenset(reaches) for gage, reaches in mapping.items()
        }
        self.provenance[source.version] = {
            "path": str(path),
            "sha256": actual_sha,
            "declared_network_version": source.version,
            "embedded_network_version": embedded_version,
            "network_version_evidence": (
                "embedded_and_declared" if embedded_version else "declared_only"
            ),
            # Source network matching is not a temporal/subrelease or geometry audit.
            "exact_subrelease_date_verified": False,
            "reach_geometry_verified": False,
            "source_reference": source.reference_url,
            "mapped_gages": len(mapping),
            "ambiguous_gages": sum(len(ids) > 1 for ids in mapping.values()),
        }

    def native_index(self, nwm_version: str) -> dict[str, int]:
        """Get only unique USGS -> NWM matches from the specified network version.

        Ambiguous crosswalk entries are excluded, never guessed.
        The caller must separately verify model-reach and geometry availability.
        """
        if nwm_version not in self._maps:
            raise ValueError(f"No registered RouteLink for NWM {nwm_version}")
        return {
            gage: next(iter(feature_ids))
            for gage, feature_ids in self._maps[nwm_version].items()
            if len(feature_ids) == 1
        }

    @property
    def registered_versions(self) -> tuple[str, ...]:
        return tuple(sorted(self._maps, key=lambda v: tuple(map(int, v.split(".")))))

    def _make_selection(
        self,
        gage: str,
        version: str,
        feature_id: int | None,
        selected: str | None,
        method: str,
        warnings: tuple[str, ...],
    ) -> ReachSelection:
        provenance = self.provenance.get(selected, {})
        candidates = {
            network: tuple(sorted(crosswalk.get(gage, ())))
            for network, crosswalk in self._maps.items()
        }
        return ReachSelection(
            gage_id=gage,
            nwm_version=version,
            feature_id=feature_id,
            routelink_version=selected,
            selection_method=method,
            version_matched=feature_id is not None and selected == version,
            source_sha256=provenance.get("sha256"),
            source_path=provenance.get("path"),
            candidate_ids_by_version=candidates,
            warnings=warnings,
        )

    def resolve(
        self, gage_id: str, nwm_version: str, *, policy: str = "strict"
    ) -> ReachSelection:
        """Prefer model-matched crosswalk; optional mismatched fallback is provisional.

        An ambiguous native mapping is never overridden by an alternative source.
        Unregistered model versions are rejected rather than silently guessed.
        """
        gage = _site_id(gage_id)
        if nwm_version not in self._maps:
            raise ValueError(f"No registered RouteLink for NWM {nwm_version}")
        if policy not in {"strict", "exploratory"}:
            raise ValueError("policy must be 'strict' or 'exploratory'")
        native = self._maps[nwm_version].get(gage, frozenset())
        if len(native) == 1:
            source_warning = (
                (
                    "The RouteLink version is declared by the local audit but "
                    "not confirmed by embedded metadata.",
                )
                if self.provenance[nwm_version]["embedded_network_version"] is None
                else ()
            )
            return self._make_selection(
                gage,
                nwm_version,
                next(iter(native)),
                nwm_version,
                "version_matched",
                source_warning,
            )
        if len(native) > 1:
            return self._make_selection(
                gage,
                nwm_version,
                None,
                None,
                "ambiguous_native",
                ("Multiple native RouteLink reaches: manual review required.",),
            )
        if policy == "strict":
            return self._make_selection(
                gage,
                nwm_version,
                None,
                None,
                "missing_native",
                ("No station mapping in the matching NWM RouteLink.",),
            )
        alternatives = [
            (version, next(iter(ids)))
            for version, mapping in self._maps.items()
            if version != nwm_version and len(ids := mapping.get(gage, ())) == 1
        ]
        if len(alternatives) == 1:
            alternative_version, reach = alternatives[0]
            return self._make_selection(
                gage,
                nwm_version,
                reach,
                alternative_version,
                "cross_version_provisional",
                (
                    "A different network version supplied this candidate. "
                    "Do not interpret it as a validated NWM association.",
                ),
            )
        method = "missing_all" if not alternatives else "ambiguous_alternatives"
        return self._make_selection(
            gage,
            nwm_version,
            None,
            None,
            method,
            ("No unique compatible crosswalk candidate was found.",),
        )
