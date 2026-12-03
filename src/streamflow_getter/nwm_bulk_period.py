"""G5c: bounded, version-aware NWM multi-cycle planning and verified-store catalog.

Reuses request_planning, G4b staging, G4c ingestion, and the G5 reader.
Each forecast initialization remains a separate immutable catalog entry.
No network I/O in planning, catalog creation, or catalog queries. Network
access is an explicit opt-in to run_bulk_period(download_missing=True).

A catalog is *not* an NWM reanalysis time series: overlapping valid times
from different initializations remain distinct; there is no implicit merge,
cycle selection, interpolation, model-version equivalence, or station mapping.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

_SHA = re.compile(r"[a-f0-9]{64}\Z")
_MAX_PLAN_CYCLES = 32


@dataclass(frozen=True)
class PeriodCyclePlan:
    """One forecast initialization, never keyed solely by its valid time."""

    date: str
    cycle: int
    product: str
    domain: str
    version: str
    lead_hours: tuple[int, ...]
    identity: str
    forecast_init_utc: str


@dataclass(frozen=True)
class BulkPeriodPlan:
    cycles: tuple[PeriodCyclePlan, ...]
    start_date: str
    end_date: str


@dataclass(frozen=True)
class PeriodCatalogReceipt:
    manifest_path: Path
    disposition: str
    cycle_count: int
    identities: tuple[str, ...]


@dataclass(frozen=True)
class PeriodReachResult:
    """Per-initialization G5 result; NEVER flatten matching valid times."""

    cycle_identity: str
    forecast_init_utc: str
    nwm_version: str
    ordered_feature_sha256: str
    result: Any


def _require_date(value: str, label: str) -> date:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be YYYY-MM-DD")
    try:
        result = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{label} must be YYYY-MM-DD") from exc
    if result.isoformat() != value:
        raise ValueError(f"{label} must be YYYY-MM-DD")
    return result


def _utc(value: str | datetime) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("Expected a timezone-aware ISO UTC timestamp") from exc
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Window times must be explicitly timezone-aware")
    return value.astimezone(timezone.utc)


def _identity(config: Any) -> str:
    """Unambiguous within supported operational CONUS short_range product."""
    return f"{config.date}/t{config.cycle:02d}z/{config.product}/{config.domain}"


def _cycle_key_from_row(row: Mapping[str, Any]) -> str:
    return f"{row['date']}/t{row['cycle']:02d}z/{row['product']}/{row['domain']}"


def plan_bulk_period(
    start_date: str,
    end_date: str,
    *,
    cycles: Iterable[int] = (0,),
    product: str = "short_range",
    domain: str = "conus",
    start_hour: int = 1,
    end_hour: int = 18,
    max_cycles: int = 7,
) -> BulkPeriodPlan:
    """Bounded offline plan; reuse exact operational dates/cycles/lead scheduling.

    G4c currently supports only contiguous short_range forecast leads. All
    combinations are validated *before* any source acquisition takes place.
    """
    if type(max_cycles) is not int or not 1 <= max_cycles <= _MAX_PLAN_CYCLES:
        raise ValueError(f"max_cycles must be from 1 to {_MAX_PLAN_CYCLES}")
    start = _require_date(start_date, "start_date")
    end = _require_date(end_date, "end_date")
    if end < start:
        raise ValueError("end_date must not precede start_date")
    if product != "short_range" or domain != "conus":
        raise ValueError("G5c currently supports only CONUS short_range forecasts")
    if type(start_hour) is not int or type(end_hour) is not int:
        raise ValueError("start_hour and end_hour must be integers")
    if isinstance(cycles, (str, bytes)):
        raise ValueError("cycles must be a finite iterable of integer cycles")
    from itertools import islice
    try:
        cycle_values = tuple(islice(iter(cycles), max_cycles + 1))
    except TypeError as exc:
        raise ValueError("cycles must be a finite iterable") from exc
    if not cycle_values or len(cycle_values) > max_cycles:
        raise ValueError("At least one cycle is required, within max_cycles")
    if len(set(cycle_values)) != len(cycle_values):
        raise ValueError("Duplicate requested forecast cycles are not allowed")
    days = (end - start).days + 1
    if days * len(cycle_values) > max_cycles:
        raise ValueError("Requested period exceeds max_cycles; reduce dates/cycles or raise bound explicitly")

    from streamflow_getter.request_planning import plan_operational_configs
    from streamflow_getter.operational_requests import _materialize_configs
    from streamflow_getter.operational_versions import resolve_operational_nwm_version

    configs = _materialize_configs(plan_operational_configs(
        start_date, end_date, cycles=cycle_values, products=(product,), domain=domain
    ))
    if len(configs) != days * len(cycle_values):
        raise ValueError("Operational planner returned an unexpected number of cycles")
    result = []
    for config in configs:
        leads = tuple(config.forecast_hours(start_hour, end_hour))
        if leads != tuple(range(start_hour, end_hour + 1)):
            raise ValueError("G4c requires contiguous forecast leads")
        version = resolve_operational_nwm_version(config)
        if version is None:
            raise ValueError("Cannot ingest unknown historical NWM version")
        result.append(PeriodCyclePlan(
            date=config.date, cycle=config.cycle, product=config.product,
            domain=config.domain, version=version, lead_hours=leads,
            identity=_identity(config),
            forecast_init_utc=f"{config.date}T{config.cycle:02d}:00:00Z",
        ))
    if len({row.identity for row in result}) != len(result):
        raise ValueError("Duplicate forecast-cycle identity")
    return BulkPeriodPlan(tuple(result), start_date, end_date)


def _safe_folder(path: str | Path, label: str) -> Path:
    folder = Path(path).expanduser().absolute()
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError(f"{label} must be an existing non-symlink directory: {folder}")
    return folder


def _sha_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _open_store(path: Path, *, verify_full_matrix: bool):
    from streamflow_getter.nwm_bulk_query import open_verified_nwm_store
    return open_verified_nwm_store(path, verify_full_matrix=verify_full_matrix)


def _store_record(path: str | Path, *, verify_full_matrix: bool, return_store: bool = False):
    folder = _safe_folder(path, "G4c store")
    store = _open_store(folder, verify_full_matrix=verify_full_matrix)
    manifest_path = folder / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("Verified G4c store manifest is missing or symlinked")
    m = store.manifest
    sim = m["simulation"]
    version = m["network"]["nwm_version"]
    identity = _cycle_key_from_row(sim)
    if version != "v" + sim["expected_nwm_version"]:
        raise ValueError("Store and simulation NWM versions do not agree")
    row = {
        "identity": identity,
        "store_path": str(folder),
        "manifest_sha256": _sha_file(manifest_path),
        "matrix_sha256": m["matrix_sha256"],
        "source_cycle_sha256": m["source_cycle_sha256"],
        "ordered_feature_sha256": m["ordered_feature_sha256"],
        "nwm_version": version,
        "feature_count": store.feature_count,
        "forecast_init_utc": store.forecast_init_utc,
        "lead_hours": list(store.lead_hours),
        "valid_times_utc": list(store.valid_times_utc),
        "date": sim["date"],
        "cycle": sim["cycle"],
        "product": sim["product"],
        "domain": sim["domain"],
    }
    return (row, store) if return_store else row


def _publish_exclusive(path: Path, record: dict) -> str:
    """Atomic manifest publication; no overwrites or orphaned .part files."""
    if path.is_symlink():
        raise FileExistsError("Refusing symlinked catalog destination")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if not path.is_file():
            raise FileExistsError("Catalog destination is not a regular file")
        if json.loads(path.read_text(encoding="utf-8")) != record:
            raise FileExistsError("Existing catalog differs from verified cycles; choose a new path")
        return "reused_verified_catalog"
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=path.parent)
    pending = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(record, output, indent=2, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        try:
            os.link(pending, path)
        except FileExistsError as exc:
            raise FileExistsError("Catalog appeared during publication; refusing overwrite") from exc
        return "published_catalog"
    finally:
        pending.unlink(missing_ok=True)


def publish_verified_period_catalog(
    store_paths: Iterable[str | Path],
    catalog_path: str | Path,
    *,
    verify_full_matrix: bool = False,
    max_cycles: int = 32,
) -> PeriodCatalogReceipt:
    """Publish index of COMPLETE verified stores; never merge their time axes.

    Fast mode delegates network/time/ID checks to G5 and binds catalog rows
    to store-manifest hashes. Full matrix rehash is opt-in at publication/open.
    """
    if type(verify_full_matrix) is not bool:
        raise ValueError("verify_full_matrix must be bool")
    if type(max_cycles) is not int or not 1 <= max_cycles <= _MAX_PLAN_CYCLES:
        raise ValueError("max_cycles out of range")
    from itertools import islice
    try:
        paths = tuple(islice(iter(store_paths), max_cycles + 1))
    except TypeError as exc:
        raise ValueError("store_paths must be a finite iterable") from exc
    if not paths or len(paths) > max_cycles:
        raise ValueError("Expected 1..max_cycles verified stores")
    rows = [_store_record(path, verify_full_matrix=verify_full_matrix) for path in paths]
    keys = [r["identity"] for r in rows]
    if len(set(keys)) != len(keys):
        raise ValueError("Duplicate forecast initialization in catalog")
    rows.sort(key=lambda r: (r["date"], r["cycle"], r["product"], r["domain"]))
    result = {"schema": 1, "kind": "nwm_bulk_period_catalog", "status": "VERIFIED", "cycles": rows}
    destination = Path(catalog_path).expanduser().absolute()
    status = _publish_exclusive(destination, result)
    return PeriodCatalogReceipt(destination, status, len(rows), tuple(row["identity"] for row in rows))


class VerifiedNWMPeriod:
    """Read-only catalog of independent forecast initialization cycles."""

    def __init__(self, manifest_path: Path, rows: tuple[dict, ...], stores: dict[str, Any]):
        self.manifest_path = manifest_path
        self.cycles = rows
        self._stores = stores

    def get_store(self, cycle_identity: str):
        """Require an explicit date/cycle/product/domain key for one store."""
        if cycle_identity not in self._stores:
            raise ValueError(f"Unknown forecast cycle: {cycle_identity}")
        return self._stores[cycle_identity]

    def get_reaches(
        self,
        feature_ids: Iterable[int],
        start_utc: str | datetime,
        end_utc: str | datetime,
        *,
        raw: bool = False,
        cycle_identities: Iterable[str] | None = None,
        allow_mixed_networks: bool = False,
    ) -> tuple[PeriodReachResult, ...]:
        """Return one result per overlapping initialization, never one flattened series.

        A cross-network request is rejected unless explicitly opted in. An
        opt-in still returns separate per-cycle results; it does NOT establish
        scientific equivalence between feature IDs in different hydrofabrics.
        """
        start, end = _utc(start_utc), _utc(end_utc)
        if end <= start:
            raise ValueError("Window end must be later than start")
        if type(raw) is not bool or type(allow_mixed_networks) is not bool:
            raise ValueError("raw and allow_mixed_networks must be bool")
        if cycle_identities is None:
            selected = {row["identity"] for row in self.cycles}
        else:
            if isinstance(cycle_identities, (str, bytes)):
                raise ValueError("cycle_identities must be an iterable, not a string")
            try:
                given = tuple(cycle_identities)
            except TypeError as exc:
                raise ValueError("cycle_identities must be an iterable") from exc
            if not given or any(type(x) is not str for x in given) or len(given) != len(set(given)):
                raise ValueError("cycle_identities must contain unique, known IDs")
            selected = set(given)
            if not selected.issubset(self._stores):
                raise ValueError("Unknown cycle identity requested")

        applicable = []
        for row in self.cycles:
            if row["identity"] not in selected:
                continue
            times = [_utc(timestamp) for timestamp in row["valid_times_utc"]]
            if any(start <= t < end for t in times):
                applicable.append(row)
        if not applicable:
            raise ValueError("No valid times in selected cycles overlap the requested window")
        fingerprints = {(row["nwm_version"], row["ordered_feature_sha256"]) for row in applicable}
        if len(fingerprints) != 1 and not allow_mixed_networks:
            raise ValueError("Mixed NWM version/network identity; select compatible cycles or opt in explicitly")
        try:
            requested_features = tuple(feature_ids)
        except TypeError as exc:
            raise ValueError("feature_ids must be an iterable") from exc
        out = []
        for row in applicable:
            store = self._stores[row["identity"]]
            result = store.get_window(requested_features, start, end, raw=raw)
            out.append(PeriodReachResult(
                cycle_identity=row["identity"], forecast_init_utc=row["forecast_init_utc"],
                nwm_version=row["nwm_version"],
                ordered_feature_sha256=row["ordered_feature_sha256"], result=result,
            ))
        return tuple(out)


def open_verified_period_catalog(
    catalog_path: str | Path, *, verify_full_matrix: bool = False
) -> VerifiedNWMPeriod:
    """Open and recheck catalog entries against current G4c source manifests."""
    if type(verify_full_matrix) is not bool:
        raise ValueError("verify_full_matrix must be bool")
    path = Path(catalog_path).expanduser().absolute()
    if path.is_symlink() or not path.is_file():
        raise ValueError("Catalog must be a regular non-symlink file")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or set(data) != {"schema", "kind", "status", "cycles"}:
        raise ValueError("Invalid catalog fields")
    if (data["schema"] != 1 or data["kind"] != "nwm_bulk_period_catalog"
            or data["status"] != "VERIFIED" or not isinstance(data["cycles"], list)
            or not 1 <= len(data["cycles"]) <= _MAX_PLAN_CYCLES):
        raise ValueError("Invalid catalog content or missing cycles")
    rows, stores = [], {}
    for old in data["cycles"]:
        if not isinstance(old, dict) or set(old) != {
            "identity", "store_path", "manifest_sha256", "matrix_sha256",
            "source_cycle_sha256", "ordered_feature_sha256", "nwm_version",
            "feature_count", "forecast_init_utc", "lead_hours", "valid_times_utc",
            "date", "cycle", "product", "domain"
        }:
            raise ValueError("Invalid catalog cycle fields")
        if not isinstance(old["manifest_sha256"], str) or not _SHA.fullmatch(old["manifest_sha256"]):
            raise ValueError("Invalid catalog manifest hash")
        current, store = _store_record(old["store_path"], verify_full_matrix=verify_full_matrix, return_store=True)
        if current != old:
            raise ValueError(f"Store changed since catalog publication: {old['identity']}")
        if old["identity"] in stores:
            raise ValueError("Duplicate catalog cycle identity")
        stores[old["identity"]] = store
        rows.append(old)
    if rows != sorted(rows, key=lambda r: (r["date"], r["cycle"], r["product"], r["domain"])):
        raise ValueError("Catalog cycles are not in date/cycle order")
    return VerifiedNWMPeriod(path, tuple(rows), stores)


def run_bulk_period(
    plan: BulkPeriodPlan,
    workspace: str | Path,
    *,
    download_missing: bool = False,
    chunk_rows: int = 16384,
    block_rows: int = 16384,
    hdf5_cache_mib: int = 16,
    timeout_seconds: float = 60.0,
    existing_store_paths: Mapping[str, str | Path] | None = None,
) -> PeriodCatalogReceipt:
    """Execute a bounded plan using verified stores before staging native data.

    ``existing_store_paths`` maps exact date/cycle/product/domain identities to
    existing, FULLY VERIFIED G4c stores. The store identity, NWM version,
    forecast initialization and exact requested lead hours must match; unlike
    a mere filename match, the raw matrix is rehashed before reuse. The
    standard period_v1 store location is also reused when already verified.

    With download_missing=False (DEFAULT), a cycle without a verified store
    requires an existing native cycle manifest and cannot issue HTTP requests.
    Only an explicit download_missing=True permits G4b to retrieve missing
    leads. A partial failure never publishes a complete period catalog.
    """
    if not isinstance(plan, BulkPeriodPlan) or not plan.cycles:
        raise ValueError("Expected nonempty BulkPeriodPlan")
    if len(plan.cycles) > _MAX_PLAN_CYCLES:
        raise ValueError("Too many cycles for one bounded period")
    if _require_date(plan.start_date, "start_date") > _require_date(plan.end_date, "end_date"):
        raise ValueError("Period dates are reversed")
    if type(download_missing) is not bool:
        raise ValueError("download_missing must be bool")
    if existing_store_paths is None:
        existing = {}
    elif isinstance(existing_store_paths, Mapping):
        existing = dict(existing_store_paths)
        if (any(type(key) is not str or not key for key in existing)
                or any(not isinstance(value, (str, Path)) for value in existing.values())):
            raise ValueError("existing_store_paths must map cycle identity strings to store paths")
    else:
        raise TypeError("existing_store_paths must be an identity-to-store-path mapping")
    for name, value in (("chunk_rows", chunk_rows), ("block_rows", block_rows), ("hdf5_cache_mib", hdf5_cache_mib)):
        if type(value) is not int or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    root = Path(workspace).expanduser().absolute()
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Workspace must be an existing non-symlink directory")
    from streamflow_getter.nwm_bulk_cycle import stage_native_bulk_cycle
    from streamflow_getter.nwm_bulk_store import ingest_verified_native_cycle
    from streamflow_getter.operational_nwm import ForecastConfig

    locations = []
    identities = set()
    for item in plan.cycles:
        config = ForecastConfig(date=item.date, cycle=item.cycle, product=item.product, domain=item.domain)
        from streamflow_getter.operational_versions import resolve_operational_nwm_version
        expected_version = resolve_operational_nwm_version(config)
        expected_hours = tuple(config.forecast_hours(item.lead_hours[0], item.lead_hours[-1])) if item.lead_hours else ()
        if (item.product != "short_range" or item.domain != "conus"
                or item.identity != _identity(config) or item.version != expected_version
                or expected_version is None or expected_hours != item.lead_hours
                or not (plan.start_date <= item.date <= plan.end_date)
                or item.identity in identities):
            raise ValueError("Malformed or duplicate period plan cycle")
        identities.add(item.identity)
        base = (item.domain, item.product, item.date, f"t{item.cycle:02d}z")
        native = root.joinpath("data", "nwm_bulk", "native", "period_v1", *base)
        stores = root.joinpath("data", "nwm_bulk", "stores", "period_v1", *base)
        store_path = stores / "zarr-zstd"
        cycle_manifest = native / f"cycle_f{item.lead_hours[0]:03d}_f{item.lead_hours[-1]:03d}.manifest.json"
        locations.append((item, native, store_path, cycle_manifest))

    unknown_keys = set(existing) - identities
    if unknown_keys:
        raise ValueError("Existing stores supplied for unrequested cycles: " + ", ".join(sorted(unknown_keys)))

    def check_reused_store(item: PeriodCyclePlan, path: Path) -> None:
        if path.is_symlink():
            raise ValueError(f"Refusing symlinked existing store: {path}")
        record = _store_record(path, verify_full_matrix=True)
        if (record["identity"] != item.identity
                or record["nwm_version"] != "v" + item.version
                or tuple(record["lead_hours"]) != item.lead_hours
                or record["forecast_init_utc"] != item.forecast_init_utc):
            raise ValueError(f"Existing store does not match requested cycle/version/leads: {item.identity}")

    # Validate ALL provided/reusable stores and all offline native prerequisites
    # before any source access, ingestion, or catalog publication.
    to_reuse: dict[str, Path] = {}
    unavailable = []
    for item, native, store_path, cycle_manifest in locations:
        if item.identity in existing:
            candidate = Path(existing[item.identity]).expanduser().absolute()
            check_reused_store(item, candidate)
            to_reuse[item.identity] = candidate
        elif store_path.exists() or store_path.is_symlink():
            check_reused_store(item, store_path)
            to_reuse[item.identity] = store_path
        elif (not download_missing and
              (cycle_manifest.is_symlink() or not cycle_manifest.is_file())):
            unavailable.append(str(cycle_manifest))
    if unavailable:
        raise FileNotFoundError("Missing verified store/native manifest (network disabled): " + "; ".join(unavailable))
    if len({str(path) for path in to_reuse.values()}) != len(to_reuse):
        raise ValueError("One existing store path was supplied for multiple forecast cycles")

    produced = []
    for item, native, store_path, cycle_manifest in locations:
        if item.identity in to_reuse:
            produced.append(to_reuse[item.identity])
            continue
        config = ForecastConfig(date=item.date, cycle=item.cycle, product=item.product, domain=item.domain)
        if download_missing:
            receipt = stage_native_bulk_cycle(
                config, native, start_hour=item.lead_hours[0], end_hour=item.lead_hours[-1],
                timeout_seconds=timeout_seconds,
            )
            cycle_manifest = receipt.manifest_path
        store_receipt = ingest_verified_native_cycle(
            cycle_manifest, store_path,
            chunk_rows=chunk_rows, block_rows=block_rows,
            hdf5_cache_mib=hdf5_cache_mib,
        )
        verified = _store_record(store_receipt.path, verify_full_matrix=False)
        if (verified["identity"] != item.identity
                or verified["nwm_version"] != "v" + item.version
                or tuple(verified["lead_hours"]) != item.lead_hours
                or verified["forecast_init_utc"] != item.forecast_init_utc):
            raise ValueError("Produced G4c store does not match requested period plan")
        produced.append(store_receipt.path)
    requested_keys = ";".join(item.identity for item in plan.cycles)
    selection = hashlib.sha256((requested_keys + ":" + ",".join(map(str, plan.cycles[0].lead_hours))).encode()).hexdigest()[:16]
    destination = root / "data/nwm_bulk/catalogs" / f"period_{plan.start_date}_{plan.end_date}_{selection}.json"
    return publish_verified_period_catalog(produced, destination)
