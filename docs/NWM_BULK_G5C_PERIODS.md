# G5c — Bounded multi-cycle planning and verified store catalog

**Baseline:** Streamflow Getter branch `feature/nwm-entire-network`, after G5b commit `e54e4ab` (December 2, 2026).

## Scope and scientific guarantee

The original downloader has validated a full NWM 3.0 CONUS short-range f001–f018 initialization, its native source manifest, its raw-int32 Zarr 3 Zstd store, and direct USGS mapping. The missing original-plan capability is coordinated retrieval across multiple dates and forecast initializations without losing initialization identity. G5c adds a small independent layer to reuse `plan_operational_configs`, `_materialize_configs`, `stage_native_bulk_cycle`, `ingest_verified_native_cycle`, and `open_verified_nwm_store`.

**G5c does not turn overlapping forecast valid times into a single reanalysis time series.** Results are returned as separate per-cycle objects, each retaining UTC initialization, model version, network fingerprint, and the original G5 query result. Model-version changes and different ordered-ID fingerprints require explicit handling; the default multi-cycle reach query refuses mixing them.

## Public APIs

- `plan_bulk_period(start_date, end_date, cycles=(0,), product="short_range", start_hour=1, end_hour=18, max_cycles=7)` expands a bounded inclusive UTC date range using existing operational planning. Fails on invalid/duplicate cycles, noncontiguous leads, unsupported product, or more than the requested bound. Pure planning; no I/O.
- `run_bulk_period(plan, workspace, download_missing=False, chunk_rows=16384, ...)` runs G4b/G4c for each independent initialization and publishes a period catalog only after all requested stores are validated. Default `download_missing=False` means **no network** and requires previously staged native cycle manifests. An explicit `download_missing=True` allows sequential network acquisition through the existing G4b implementation. Per-cycle staged files/stores remain reusable on failure; an incomplete period catalog is never published.
- `publish_verified_period_catalog([store_path, ...], catalog_path, verify_full_matrix=False)` catalogs already verified G4c stores without redownloading or reingesting. Store paths remain outside Git. Publication uses temporary file plus hard-link, never overwrites incompatible catalog contents. `verify_full_matrix=True` rehashes actual Zarr values when creating the catalog.
- `open_verified_period_catalog(catalog_path, verify_full_matrix=False)` reopens all G5 stores and binds catalog entries to their current manifest checksums/identities. Fast open validates store manifests, timestamps, feature-ID hash and Zarr shape; full raw-matrix parity on every open is an opt-in.
- `period.get_reaches(feature_ids, start_utc, end_utc, ...)` returns an ordered tuple of `PeriodReachResult`, **one per matching forecast initialization**. Time windows are half-open UTC. `period.get_store(cycle_identity)` accesses exactly one named G5 store. There is no automatic ensemble aggregation or latest-forecast preference.

## Data identity / safety

- A cycle identity is `<date>/t<cycle>z/<product>/<domain>`, for example `2026-04-19/t00z/short_range/conus`.
- The catalog holds exact source-cycle, raw-matrix, and ordered-network fingerprints per cycle, plus the store manifest SHA-256, NWM version, UTC initialization, leads, and valid times. Catalog data does not replace individual source/store manifests or validate external topological equivalence.
- Catalogs may include different NWM versions as separate entries, but combining reaches from them is rejected by default. `allow_mixed_networks=True` is explicit and **does not claim cross-version hydrologic equivalence**.
- The initial production G4c backend currently supports CONUS `short_range`, contiguous forecast leads, and Zarr 3 Zstd. This is an implementation boundary, not a claim that all NWM products are already supported.
- No notebooks, existing operational readers, RouteLink crosswalks or original NWM NetCDF files are modified. GIS basin membership remains a separate future research study.

## Offline acceptance, Mac live smoke and next experiment

The G5c synthetic test suite covers multiple initialization identities, duplicate-date/cycle validation, planning bounds, idempotent catalog publication, refusal to overwrite conflicting catalogs, manifest tampering, source-version separation, timezone-aware queries, and failure without publishing an incomplete catalog.

Run `pytest -q tests/test_nwm_bulk_g5c_period.py` under the locked operational environment. Then run `examples/check_nwm_g5c_existing.py`, which catalogs **the already verified April 19 G4c store only**, runs a period plan without network access, and executes a cycle-aware raw reach query.

**Do not call a one-cycle smoke test proof of multi-cycle acquisition.** Once it passes, the next live gate is one additional forecast initialization, staged and stored in a separate directory, followed by a 2-cycle catalog and a query where valid times overlap. This should measure source transfer/disk/RSS separately; expected SHA-256 cannot be invented for unverified new objects.

G6 still requires complete project regression, interruption/recovery and manifest-damage tests, memory controls, bounded period benchmarks and final documentation/review. Avoid claiming full release readiness before those gates.

## Mac validation — December 2, 2026

- 34 G5c offline tests passed.
- Bounded four-cycle planning passed.
- Existing NWM 3.0 national Zarr store cataloged.
- Cycle-aware reach and UTC queries passed.
- Real two-cycle acquisition remains pending.
