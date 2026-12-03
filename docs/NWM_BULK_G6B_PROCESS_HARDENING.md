# G6b — Cross-process publication and crash-state verification

**Status:** Experimental deterministic tests; requires user-side Mac validation.
**Source revision:** After G6a `nwm_bulk.py` symlink-directory safeguard; on branch `feature/nwm-entire-network`.

## Scope

Four offline pytest tests exercise real operating-system processes with small synthetic payloads. No NWM HTTP requests, national NetCDF, Zarr writes, or RouteLink access occur. Each test uses pytest `tmp_path` and bounded timeouts. This phase does not automatically recover orphan files, delete stale locks, or modify production code.

| Test | Acceptance condition |
|---|---|
| Two competing native G4a publishers | Exactly one file/manifest pair wins; other gets collision; byte/hash integrity retained |
| Simulated process crash between native file and manifest hard links | Orphan data is **blocked**, never treated as VERIFIED; manual recovery is still required |
| Two competing G4b cycle-manifest publishers | Exactly one immutable manifest wins; no overwrite |
| Independent process holds G4c store lock | A second writer is rejected; it must not remove the first process's lock |

These tests complement the G6a thread-level tests. They **do not** prove G4c's behavior under simultaneous full-store writes, cross-platform atomics, filesystem crash durability, or automated recovery across process death. After G6b validation, assess recovery policy for orphan native files and stale G4c locks, then document and test any chosen remediation before labeling recovery automatic.

## Safety

Do not run these tests inside the national data workspace. They use pytest temporary paths and synthetic data only. Cross-process test processes will be terminated if a test fails or times out. Never remove lock files under the actual national-data workspace as part of this test.

## Run

```bash
cd /Users/gonzalo/Documents/streamflow_getter
uv run --locked --extra operational pytest -q tests/test_nwm_bulk_g6b_process.py
```

If the command passes, rerun `uv run --locked --extra operational --extra spatial --extra parquet --extra notebook pytest -q tests/ benchmarks/test_*.py`, inspect the Git diff, and stage only the G6a/G6b code, tests and docs. The existing source files and notebook remain untouched except the already-tested two-line G6a protection.
