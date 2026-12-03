# G5b — Strict, version-qualified USGS station queries

**Baseline:** `feature/nwm-entire-network`, G5a commit `088271f`, verified local 18-lead NWM 3.0 CONUS short-range Zarr store.

## Scientific boundary

The file `troute-lab/repro/network_stats/data/RouteLink_CONUS.nc` was located (256.89 MiB), but its **actual canonical USGS crosswalk digest has not yet been classified**. A filename, file size, raw feature IDs, and a matching numeric version label alone are insufficient. The repository's existing known crosswalk SHA-256 registry is authoritative for the current supported NWM 3.0/3.1 crosswalks.

The existing `reach_resolution.validate_routelink_compatibility` allows unknown classifications for backward compatibility. **G5b deliberately strengthens this:** unknown or known-mismatched RouteLink crosswalks are rejected before any USGS query. This does not change the legacy function or its tests.

## New module

`src/streamflow_getter/nwm_bulk_gages.py` adds `open_verified_nwm_gage_store(store_path, routelink_path, *, engine=None, verify_full_matrix=False)` and a `VerifiedNWMGageStore` wrapper with `get_gages(gage_ids, *, lead_hours=None, raw=False)` and `get_gage_window(gage_ids, start_utc, end_utc, *, raw=False)`.

It reuses `load_gage_index_with_provenance`, `classify_gage_index_version`, `validate_routelink_compatibility`, `resolve_gages`, and G5's existing `open_verified_nwm_store/get_reaches/get_window`. No custom RouteLink parsing, no duplicate source reader, no ID padding, no NWM data downloads or store modification. Each returned `GageQueryResult` preserves requested station IDs, mapped feature IDs, lead times, units, raw/decoded flags, and crosswalk and network fingerprints.

The wrapper enforces canonical crosswalk-content provenance and a known NWM version match, then relies on G5's exact feature-ID validation. It does not infer hydrological equivalence between different networks, and does not generalize a mapping across versions.

## Current limitations

- The existing RouteLink builder materializes `link` and `gages` arrays and can use significant memory; no claim of bounded memory for this **index creation** step. G5 discharge queries remain selective.
- If the available `RouteLink_CONUS.nc` is classified as 3.1 or unknown, do **not** use it with the verified NWM 3.0 store. Locate or obtain a verified 3.0 RouteLink crosswalk; do not rewrite provenance or force acceptance.
- Only one forecast initialization / NWM short-range store is supported by the current G5 opener. USGS station numbers are **exact strings**; leading zeros are preserved.
- An offline test uses a synthetic small fake version registry. Live validation must confirm the actual digest and the NWM 3.0 classification, then exercise a real station query.

## Manual verification before live query

```bash
cd /Users/gonzalo/Documents/streamflow_getter
uv run --locked --extra operational --extra spatial python examples/check_nwm_g5b_routelink.py
```

If `G5B_ROUTELINK_COMPATIBLE=PASS`, proceed to real G5b query tests. If it prints `BLOCKED`, retain the result and find a known NWM 3.0 asset. Do not proceed by manually overriding the expected network version.


## G5b real-data validation — December 2, 2026

- NWM version: 3.0.
- Verified RouteLink CONUS direct USGS mappings: 8,660.
- Canonical crosswalk SHA-256: `3e4232517ce3958bebfa7d9d66826f8ee59c34f0b5b90fb540c3d4ab159d2c68`.
- Version-qualified derived crosswalk: `nwm30_usgs_gage_crosswalk.nc`, stored outside Git.
- Derived crosswalk size: 376.93 KiB.
- Public `open_verified_nwm_gage_store()` validation: PASS.
- Real USGS station queries: PASS for `01010000` and `01010070`.
- Exact NWM feature IDs: `4289887` and `4289553`.
- UTC window and direct feature-query numerical parity: PASS.
- Scope: direct RouteLink gage associations only; spatial USGS basin membership is deferred.
- Other NWM network versions require separately compatible crosswalks.
