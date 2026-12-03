# NWM Bulk — G6a Publication & Recovery Hardening

**Status:** proposed G6a incremental check, pending validation against the Mac repository.
**Baseline:** `feature/nwm-entire-network`, `a48a420`; 1,520 tests passed in 4.77 s on December 2, 2026. No benchmark or scientific data were changed by the original full-suite run.

## Scope

This is a deliberately narrow **G6 hardening** increment. It does not change the validated `operational_nwm.py` readers, scientific contracts, RouteLink lookups, catalog semantics, or local NWM datasets. It adds one preflight check in G4a to reject a symlinked **destination directory**; G4a already rejects symlinked published source files and manifests. It also adds deterministic tests using tiny synthetic byte streams for failure-injection paths.

## Test scenarios

| Case | Expected behavior |
|---|---|
| Publish then reuse one lead | Complete verified file+manifest, no repeat HTTP |
| Midstream connection reset | No published file/manifest and no leftover temporary parts; a later retry can publish |
| Interruption after the data hard link but before the manifest hard link | **Orphan data file stays blocked** and must not be silently marked verified |
| Another writer creates the destination during transfer | Reject without overwriting its file or publishing a manifest |
| Output directory is a symlink | Reject **before HTTP** (small G6a source patch) |
| Two concurrent workers stage the same lead | One published verified result, one collision, no corrupted output |
| Conflicting existing cycle manifest | Reject and leave original manifest intact |
| Concurrent cycle manifest collision | Reject rather than replace the other writer's manifest |

This suite exercises Python exception paths and a two-thread collision, **not an actual OS process kill/power loss** or durability guarantees after disk flush. Memory budgets, source-object change during retry, stale-lock policy, and multiple-process crash recovery are pending.

## Important existing limitation

G4a publishes a verified NetCDF file and its JSON manifest separately using hard links. If the process is interrupted between the two links, it may leave an unmanifested file. The existing code correctly refuses to reuse that file, but **does not automatically recover it**. Do not manually delete or relabel a production file from a test outcome. A future G6 recovery design should use explicit hash + source identity reconciliation and never forge missing remote provenance.

G4c uses an exclusive `.lock` file and publishes a temporary directory by rename; existing tests already verify that a competing lock is not removed. We still need a controlled multi-process interruption test, a stale-lock policy, and a final review of store publication atomicity before calling G6 complete.

## Git scope

Stage only:

- `src/streamflow_getter/nwm_bulk.py`
- `tests/test_nwm_bulk_g6a_recovery.py`
- `docs/NWM_BULK_G6A_FAILURE_INJECTION.md`

Do not stage ZIP archives, the patch runner, the NWM NetCDF/Zarr data, RouteLink assets, or temporary READMEs.

## Acceptance gates

1. New eight synthetic G6a tests pass on the Mac (all offline).
2. Full `uv run --locked --extra operational --extra spatial --extra parquet --extra notebook pytest -q tests/ benchmarks/test_*.py` passes.
3. `git diff --check` passes; source diff contains only the intended preflight guard, plus new tests/docs.
4. Record unresolved crash recovery and concurrency limitations honestly; do not claim G6 is finished.
