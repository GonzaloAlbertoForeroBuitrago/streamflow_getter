# Streamflow Getter — G4c: verified native-cycle → Zarr 3 store

**Stage:** G4c, initial offline production storage integration\
**Working branch:** `feature/nwm-entire-network`\
**Previously verified baseline:** G4b commit `e7cc6a6` and full f001–f018 native cycle, 2026-04-19 t00z, NWM 3.0 CONUS `short_range`.\
**Status:** Ready for Mac validation; do not label production G4/G5 complete.

## Objective

Read the **already verified** G4b cycle manifest and the local native NetCDF files, then write a compact, raw-int32 `(feature_id, lead_hour)` Zarr 3 store. The first supported case is CONUS short-range with contiguous positive forecast lead hours. The default is Zarr 3 / Blosc Zstd level 3 / `(16384, 18)` chunks for the verified 18-lead cycle. This is a workload-specific measured candidate, not a general optimal configuration.

## Added files and precise integration point

- `src/streamflow_getter/nwm_bulk_store.py` — new standalone module; entry point `ingest_verified_native_cycle(cycle_manifest_path, store_dir, *, chunk_rows=16384, block_rows=16384, hdf5_cache_mib=16, expected_matrix_sha256=None)`.
- `tests/test_nwm_bulk_g4c_store.py` — offline synthetic data, safety checks, and Zarr integration assertions.
- This document (`docs/NWM_BULK_G4C_VERIFIED_ZARR_INGEST.md`).

Existing `operational_nwm.py`, G4a `nwm_bulk.py`, G4b `nwm_bulk_cycle.py`, reference caching, notebooks, and all existing selective readers remain untouched. There is no HTTP in G4c.

## Scientific and provenance gates

1. Require a G4b `nwm_native_forecast_cycle` manifest with `VERIFIED` status, supported simulation identity, contiguous leads, network contract, exact generation/ETag and per-file metadata.
2. Recheck each local source filename, manifest, SHA-256, size, NWM version, UTC timestamps and source-data contract. Reject symlinks at input file paths. No unverified fallback or network download.
3. Validate the native `feature_id` array's exact ordered SHA-256 against the already G4a-validated network; IDs and raw discharge are stored separately, preserving integer types and source encoding bits.
4. Stream bounded `(reach, lead)` `int32` blocks from 18 HDF5 files using an adjustable source cache (default 16 MiB/file); do not create a national Python dict or decoded float array.
5. Check full raw-matrix SHA-256 and fill/zero counts on both written and reopened Zarr content. Check native source-file SHA-256 again after ingestion. Only then publish the store and `_SUCCESS` marker.
6. On repeated calls, recheck the existing stored content against its recorded manifest and source identities; refuse mismatched or incomplete targets.

The expected raw matrix SHA-256 for the April 19, 2026 t00z cycle is:

`53aeae3b370f7b8816934b069d35ccc8e659400b781aca43598b0cc358996099`

The separate ordered feature ID SHA-256 is:

`ef516914c81d657c55a49e238a122e98c5dc02883533fc3ab65278718561890c`

The scientific contract and existing G4b manifests remain the reference; matching the above hashes does not imply cross-hydrofabric spatial equivalence.

## Output and limits

An individual store directory contains `raw_flow.zarr/`, `feature_ids.npy`, `manifest.json`, `_SUCCESS`. It is assembled under a hidden temporary directory in the target parent and renamed only after full parity. A per-target `.lock` guards **cooperating** writers; a lock left after a crash requires inspection and manual recovery. A failed operation deletes only its own temporary store and its own lock; it must not delete another process's lock or overwrite an existing store. This is atomic namespace publication, not a guarantee of durability across sudden power loss or arbitrary concurrent non-cooperating writers.

**Not yet implemented:** general product/version coverage, analysis t0, persistent progress/chunk resume inside a store, end-to-end HTTP-range recovery, optimized audit-memory profiling, production selective-query API (G5), optional CLI, source freshness beyond locally recorded object generation, and complete G6 regression/PR review. G4c is not a benchmark proving universal fastest query geometry.

## Mac validation

The source tree is `/Users/gonzalo/Documents/streamflow_getter`; ZIPs are placed under its `examples/` directory. Use a new destination under `/Users/gonzalo/streamflow_getter_workspace/data/nwm_bulk/stores/`, never under Git or inside the native input directory. The first real test should pass the existing `cycle_f001_f018.manifest.json` and `expected_matrix_sha256` above. A second identical call must return `reused_verified_store` without downloading or rewriting. Verify that `git diff --check` remains clean and stage only the new three reviewable files after tests pass.

## Provenance and evidence

G0: native source encoding and metadata; G1: offline scientific contracts; G2: verified GCS generation and SHA; G3: 18-lead full-array equality and chunk benchmarks; G4a: verified single-lead staging; G4b: 18-lead complete-cycle receipt and local reuse. This document records a proposed G4c acceptance gate; first real Mac parity result is still pending.
