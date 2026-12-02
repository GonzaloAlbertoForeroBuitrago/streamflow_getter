# Streamflow Getter — G4b Native Forecast-Cycle Staging

**Status:** offline candidate for Mac validation (December 2, 2026). Do not mark G4b accepted until repository tests and an actual f001 reuse smoke pass.

**Integration:** This is a *new*, narrowly scoped `src/streamflow_getter/nwm_bulk_cycle.py` module. It **reuses** the existing G4a `plan_native_bulk_leads` and `stage_native_bulk_lead`; it **does not modify** the validated G4a module, selective NWM readers, reference cache, notebook, or experiment stores.

## Contract

- `stage_native_bulk_cycle(config, destination_dir, start_hour=1, end_hour=18, expected_sha256_by_lead=None, timeout_seconds=60.0)` plans supported leads using the existing `ForecastConfig` and stages them **sequentially**, one complete source file at a time. Each call to G4a validates source metadata and timestamps, SHA-256, generation and ETag, and publishes an individual immutable file and verified manifest.
- Repeated calls rehash and reuse verified files **without a new HTTP fetch**. This is per-file *restart/reuse*, not HTTP byte-range resumption. Partially received files are not considered verified.
- The G4b coordinator reads each G4a manifest, checks exact source identity, verifies agreement with the G4a receipt, and requires all contracts to pass the existing `validate_same_cycle()` network / raw-encoding / UTC agreement gate. Missing, misordered or incompatible leads block cycle publication.
- Only after all source files are verified and compatible does it exclusively publish a deterministic `cycle_fNNN_fMMM.manifest.json` in the caller-provided destination. A crash before this point leaves individual verified files reusable without producing a falsely complete cycle. A differing existing cycle manifest is **never overwritten**.
- Cycle manifests refer to files by relative filename. They contain source provenance, ordered network hash, raw CF scale/offset bits, per-lead hashes and object generations, and total source bytes. They do **not** represent a committed Zarr or query store.

## Acceptance gates

1. Offline G4b tests + G4a regression tests pass in the repo.
2. Existing G4a f001 is reused without network access, and G4b creates a 1-lead cycle manifest in the same verified destination directory.
3. Extend the live smoke to f001–f002, verifying a fresh f002 source and a new f001–f002 manifest. Do not fetch the full 18-lead cycle before reviewing these results and memory behavior.
4. For a full cycle, use the 18 existing local baseline files and expected SHA-256 per lead when verified and relevant, but never assume local file identity implies remote object equality. Require exact source object generation metadata and content hashes.
5. Full 18-lead native staging, persistent recovery behavior, and Zarr/queries remain open. Storage ingestion and whole-network query API are separate increments.

## Residual risks and scope limits

- G4a currently uses a two-object publication sequence (source file, then its manifest); a crash in that narrow gap can leave an orphaned native file that G4a safely refuses to overwrite. Automated orphan remediation is **not implemented** and belongs to recovery hardening.
- The cycle manifest is a separate publication marker, not a transaction that atomically publishes all leads at once. Completion is gated by individually verified per-lead receipts.
- Reading a stored manifest assumes G4a validated the data at initial publication and rehashed the source file on reuse. G4b does not re-run full scientific extraction on the already verified same file.
- Simultaneous processes working in the exact same output directory are not an accepted workflow yet. No network retry/backoff, alternate source provider, or multi-cycle merging is introduced here.
- This package contains **no** native national NetCDF files, credentials, ZIPs for Git, or large benchmark output. Keep runtime files under `~/streamflow_getter_workspace/`.

## Local repository files

- Add `src/streamflow_getter/nwm_bulk_cycle.py`.
- Add `tests/test_nwm_bulk_g4b_cycle.py`.
- Add `docs/NWM_BULK_G4B_CYCLE_STAGING.md`.
- Leave `src/streamflow_getter/nwm_bulk.py`, `src/streamflow_getter/operational_nwm.py`, and the validated notebook unchanged.

**Research baseline for smoke:** NWM v3.0 CONUS short-range, `2026-04-19` `t00z`, f001; expected file SHA-256 `866bb0f5427c415a7e471525385a711ac5f8ba1613d91bd07a33cc28581596f7`, ordered reach SHA-256 `ef516914c81d657c55a49e238a122e98c5dc02883533fc3ab65278718561890c`, GCS generation `1776563247086166` as observed in the prior verified E1/G4a tests. Existing G4a staging directory: `~/streamflow_getter_workspace/data/nwm_bulk/native/g4a-validation/conus/short_range/2026-04-19/t00z`.
