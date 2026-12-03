# Streamflow Getter — NWM entire-network discharge workflow

**Status:** Verified Python workflow for operational CONUS `short_range` `channel_rt` forecasts; release hardening in progress.

**Validated demonstration:** NWM 3.0, April 19–20, 2026.

**Scope:** download, verify, store and query all NWM `feature_id` discharge values. Statistical model evaluation, streamgage-basin spatial membership, and public bulk CLI commands are not part of this capability.

## What is implemented

- **Native acquisition:** `streamflow_getter.nwm_bulk.stage_native_bulk_lead` retrieves one NetCDF source file; `nwm_bulk_cycle.stage_native_bulk_cycle` stages an inclusive, contiguous lead range, validates per-lead metadata, and publishes a cycle manifest only when complete.
- **Lossless local storage:** `nwm_bulk_store.ingest_verified_native_cycle` ingests *verified* native data into Zarr 3 / Zstd, preserving native `int32` discharge values, scale and offset bit patterns, fill values, ordered feature IDs, and reference/valid UTC timestamps. It verifies the matrix before publication.
- **Single-cycle queries:** `nwm_bulk_query.open_verified_nwm_store` returns `get_reaches`, `get_window` and streaming `get_snapshot` methods. Missing values remain distinct from valid zero discharge.
- **Direct USGS associations:** `nwm_bulk_gages.open_verified_nwm_gage_store` accepts a *classified, version-compatible* RouteLink gage crosswalk. Exact USGS strings (including leading zeroes) are required. These are **direct gage–reach mappings**, **not** claims that a reach lies inside a USGS basin.
- **Multi-cycle acquisition/catalog:** `nwm_bulk_period.plan_bulk_period` and `run_bulk_period` retain each initialization as a separate catalog entry and allow an explicit mapping of already-verified Zarr stores. `open_verified_period_catalog` returns one result **per overlapping forecast initialization**, not a merged series.
- **Explicit recovery:** `nwm_bulk_recovery.recover_orphan_native_lead` handles a file published before its manifest, only under strict operator conditions. It is never invoked automatically.

The existing selective NWM readers and validated NWM–GEOGLOWS–USGS notebook are unchanged. These bulk APIs are Python-level modules; the existing `streamflow-getter` command is **not** documented as a bulk CLI.

## Installation and storage placement

Inside the `streamflow_getter` repository:

```bash
uv sync --locked --extra operational --extra spatial --extra parquet --extra notebook
```

Keep **all** large NetCDF, Zarr, routing files, scratch data, and benchmark CSVs outside Git, in a dedicated workspace (for example, `$HOME/streamflow_getter_workspace`). Source control should contain code, tests, modest examples and documentation only.

## 1. Inspect a verified Zarr store (read only)

A validated NWM 3.0 national store contains 2,776,734 reaches × 18 leads. Use the read-only example in `examples/nwm_bulk_read_only_demo.py`:

```bash
uv run --locked --extra operational --extra spatial python \
  examples/nwm_bulk_read_only_demo.py \
  --store "$HOME/streamflow_getter_workspace/data/nwm_bulk/stores/g4c-validation/conus/short_range/2026-04-19/t00z/zarr-zstd-16384" \
  --reaches 101 179 \
  --max-leads 3
```

By default this demonstration rechecks the full raw-matrix hash, reads a small reach batch, and prints its initialization and valid times. It performs **no network access, no data writes, and no store modification**. With `--snapshot-time 2026-04-19T03:00:00Z`, it additionally streams the national snapshot in bounded blocks.

## 2. Query by exact NWM feature ID

```python
from streamflow_getter.nwm_bulk_query import open_verified_nwm_store

store = open_verified_nwm_store('/path/to/verified/zarr-store', verify_full_matrix=True)
series = store.get_reaches([101, 179], lead_hours=[1, 2, 3], raw=False)
print(series.feature_ids, series.valid_times_utc, series.values, series.units)

window = store.get_window(
    [101], '2026-04-19T02:00:00Z', '2026-04-19T04:00:00Z', raw=True
)
reach_total = 0
for block in store.get_snapshot('2026-04-19T03:00:00Z', block_rows=16384, raw=True):
    reach_total += len(block.feature_ids)
assert reach_total == store.feature_count
```

`get_window` uses a **half-open** `[start, end)` UTC window. The snapshot method yields an iterator; do not convert a national snapshot to a giant Python dictionary or long-form Pandas table. Pass `raw=True` to retain source `int32` encoding. With `raw=False` the results are CF-decoded m³/s with `NaN` for source fill values.

## 3. Query by USGS station (direct RouteLink mapping)

The validated NWM 3.0 CONUS gage crosswalk has **8,660** direct mappings and the canonical SHA-256 below:

`3e4232517ce3958bebfa7d9d66826f8ee59c34f0b5b90fb540c3d4ab159d2c68`

The derived compact crosswalk lives outside Git (example workspace path: `data/nwm_bulk/crosswalks/nwm30_usgs_gage_crosswalk.nc`). Use only with a matching NWM 3.0 store:

```python
from streamflow_getter.nwm_bulk_gages import open_verified_nwm_gage_store

reader = open_verified_nwm_gage_store(
    '/path/to/nwm30/verified/zarr-store',
    '/path/to/nwm30_usgs_gage_crosswalk.nc',
    engine='h5netcdf',
    verify_full_matrix=True,
)
result = reader.get_gages(['01010000', '01010070'], lead_hours=[1, 2, 3])
print(result.gage_ids, result.feature_ids, result.values, result.valid_times_utc)
```

Keep station identifiers as **strings**; do not remove or infer leading zeroes. Unknown, ambiguous or unclassified crosswalks are rejected. The available `RouteLink_CONUS.nc` fingerprint for NWM **3.1** must **not** be used with an NWM **3.0** store. Spatial basin membership for unmapped reaches is a separate, deferred study.

## 4. Plan a bounded period and reuse existing verified stores

`plan_bulk_period` plans offline. Its default `max_cycles=7` bounds the total number of requested **forecast initializations**; the internal hard ceiling is **32**, even if a larger `max_cycles` is requested. A requested date range may contain many days, but the product of days and cycles must stay within the chosen limit.

Current period ingestion support is limited to **CONUS `short_range` with contiguous lead hours**. It is **not** a general multi-product or NWM-version-equivalence workflow.

```python
from pathlib import Path
from streamflow_getter.nwm_bulk_period import (
    plan_bulk_period, run_bulk_period, open_verified_period_catalog,
)

workspace = Path.home() / 'streamflow_getter_workspace'
plan = plan_bulk_period(
    '2026-04-19', '2026-04-19', cycles=(0, 12),
    start_hour=1, end_hour=18,
)
existing = {
    '2026-04-19/t00z/short_range/conus': workspace / 'data/nwm_bulk/stores/g4c-validation/conus/short_range/2026-04-19/t00z/zarr-zstd-16384',
    '2026-04-19/t12z/short_range/conus': workspace / 'data/nwm_bulk/stores/g5c-validation/conus/short_range/2026-04-19/t12z/zarr-zstd-16384',
}
receipt = run_bulk_period(
    plan, workspace, existing_store_paths=existing, download_missing=False,
)
period = open_verified_period_catalog(receipt.manifest_path, verify_full_matrix=True)
forecast_results = period.get_reaches(
    [101, 4289887], '2026-04-19T13:00:00Z', '2026-04-19T16:00:00Z', raw=True,
)
for item in forecast_results:
    print(item.cycle_identity, item.forecast_init_utc, item.result.valid_times_utc)
```

This reuses **exact** stored lead coverage and network/initialization identities and creates at most a small period-catalog JSON outside Git. It will not download NWM files. A partial f001–f003 store **cannot** substitute for f001–f018. Reused stores are checked by full raw-matrix hash. Catalogs are read-only indexes, not a merged national time series.

`run_bulk_period(..., download_missing=True)` **explicitly opts into NWM downloads** for missing cycles. Estimate source volume and free disk before using it, and begin with a small bounded request. Native lead and cycle staging APIs are themselves network-capable and must also be used intentionally.

## 5. Source identity, performance and limits

| Rule | Meaning |
|---|---|
| Simulation identity | Preserve date, initialization cycle, product, domain, lead and valid time; do not silently combine forecasts with overlapping valid times |
| Network identity | Verify model version and ordered `feature_id` fingerprint; an identical version string alone does not establish spatial/hydrofabric equivalence |
| Numeric values | Preserve raw `int32`, native `float32` scale/offset **bits**, `_FillValue`, valid zero discharge, and UTC provenance |
| Missing data | Distinguish raw fill `-999900` from valid 0; decoded missing values become `NaN` |
| Local reuse | Re-check verified file/store hashes; reuse alone does **not** establish that a remote GCS object has remained fresh |
| Planning bounds | `max_cycles` defaults to 7; hard maximum 32; 18 is the highest `short_range` forecast lead |
| Memory | Tested source audit peaked near 858 MiB RSS; the full storage benchmark reached approximately 1.2–1.4 GiB RSS. These are observations, **not** enforced memory caps or all-hardware guarantees |
| Tested sample | 18-lead NWM 3.0 t00z April 19, 2026: source NetCDF 245.38 MiB; Zarr-Zstd `(16384, 18)` approximately 32.44 MiB; these are workload-specific measurements |

## 6. Recovery and operator policy

- **No manifest:** A complete native file without its verified manifest is rejected by normal staging. Only after assessing the incident, with a known trusted SHA-256, use the *explicit* `recover_orphan_native_lead` procedure described in `docs/NWM_BULK_G6C_EXPLICIT_ORPHAN_RECOVERY.md`. It performs an additional full source download to establish matching bytes and trustworthy source generation metadata.
- **Corrupt or contradictory manifest:** Never silently overwrite it or reinterpret the file as verified. Inspect manually and use a new destination when appropriate.
- **Store lock:** Do not delete a `.lock` just because a PID appears absent; verify no writer remains active and review shared-filesystem conditions.
- **Interrupted multi-cycle operation:** Complete verified per-lead files and stores may be reused; a partial run must **not** publish a complete period catalog.
- **Atomicity:** Publication and no-overwrite guarantees are tested for the supported local filesystems. Full power-loss durability and hostile concurrent filesystem modification are outside the demonstrated guarantees.

## 7. Validation and release boundaries

The confirmed G6c regression baseline on the development Mac was **1,549 passed** with:

```bash
uv run --locked --extra operational --extra spatial --extra parquet --extra notebook \
  pytest -q tests/ benchmarks/test_*.py
```

The full workflow has been exercised on an April 19–20, 2026 NWM 3.0 dataset, including a partial three-lead cycle, source hashes, store hashes, direct USGS associations, overlapping valid times, and reuse. **This does not verify arbitrary historical/modern dates or all other products/hydrofabric revisions.**

Still required before a release/PR can be called complete: resource-limit policy review, clean environment validation, final documentation/tests and minimal focused Git diff. Exclude the local ZIP/README experiments and all large downloaded data. A bulk CLI is optional and has not been established by the current source audit.
