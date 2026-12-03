# G5d — Reuse existing verified G4c cycle stores

**Status:** implementation candidate; Mac verification pending. This is a small change to the G5c period orchestrator, not a storage-format change.

## Problem documented by G5c validation

Existing `run_bulk_period()` always targets its private `period_v1` native/store layout. It can therefore duplicate files or download cycles that were already acquired and validated through G4b/G4c under independent experiment directories. The April 19 t00z and t12z stores, plus April 20 t00z f001–f003, already exist and passed independent multi-date catalog tests.

## Change and scope

- Extend `run_bulk_period(..., existing_store_paths=None)` to accept an explicit map of exact `YYYY-MM-DD/tHHZ/product/domain` cycle identities to existing verified G4c stores.
- Prefer supplied verified stores, then reuse existing verified `period_v1` stores, then stage/ingest missing cycles only when necessary.
- Verify full raw matrix hash on reused stores, plus initialization UTC, NWM version, identity, and the **exact** requested lead list. The existing source-manifest checks remain in the G4c store opener.
- Default `download_missing=False` remains unchanged. Preflight all store references and all required offline native manifests before any network or conversion step.
- Never overwrite an incompatible, symlinked, or mismatched store. Never publish a complete period catalog after a partial failure.
- Retain the existing G5c catalog query semantics: overlapping forecast valid times stay in independent initialization results; mixed networks require an explicit opt-in.

## Boundaries

This G5d change does **not** discover stores across arbitrary directories. Users supply paths explicitly, removing ambiguity. It also does not treat a partial f001–f003 store as a substitute for an f001–f018 store. If a plan requests a different lead window, the path is rejected, not silently relabeled. A mixed-coverage 3-cycle catalog already exists through `publish_verified_period_catalog(...)`, but `plan_bulk_period` applies a uniform lead window to all planned cycles. Broader catalog discovery, CLI, concurrency, crash recovery, multi-version integration and full regression remain G6/future work.

## Offline acceptance

`tests/test_nwm_bulk_g5d_reuse.py` exercises reuse, automated standard-location reuse, identity mismatch, version mismatch, lead-window mismatch, initialization mismatch, invalid registries, offline preflight and explicit network opt-in. Network/staging functions are mocked; no remote requests or large files are needed.

## Mac smoke

`examples/check_nwm_g5d_reuse_existing.py` uses verified stores for April 19 t00z/t12z (f001–f018) and April 20 t00z (f001–f003) without downloading anything. It creates small period catalogs under the external workspace and checks read-only query parity. Acceptance: `G5D_NO_DOWNLOAD_REUSE=PASS`.

## Measurement/provenance caveat

G5d verifies existing G4c source/scientific manifests and raw-matrix hashes; that does not prove transfer speed or change model-version compatibility. Current tested NWM network is v3.0, CONUS short-range. Direct USGS gage lookups remain version-qualified; spatial basin membership is separately deferred.
