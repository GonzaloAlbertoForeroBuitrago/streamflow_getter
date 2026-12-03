# G6c — Explicit native-orphan recovery after a publication interruption

**Status:** Additive, opt-in recovery helper ready for user-side validation; **not** automatic recovery.

## Why

A G4a process may crash after hard-linking a complete NetCDF file but before
publishing its verified JSON manifest. G4a correctly refuses to reuse this
unmanifested file. G6b proved this with an actual terminated subprocess.

## Chosen policy

Add `streamflow_getter.nwm_bulk_recovery.recover_orphan_native_lead`.
This routine **does not change G4a's strict default behavior**.
It requires an existing file-without-manifest and a caller-supplied exact
lowercase 64-hex SHA-256. Before creating the absent manifest, it:

1. Rejects symlinked/incompatible or missing destination states.
2. Hashes the complete orphan and checks native source/version/UTC/encoding.
3. Downloads the same source again through validated G4a into a unique temporary
   directory **under the same destination directory**.
4. Requires the fresh transfer to match the expected SHA-256 and independently
   validates its scientific contract and GCS generation.
5. Rehashes the orphan, confirms the same scientific contract, then exclusively
   hard-links the newly verified manifest into the original directory.
6. Revalidates the final local file/manifest pair using G4a's normal reuse check.

The **manifest generation and ETag originate from the fresh transfer** of the
same bytes; this operation never guesses provenance from an orphan.
It never deletes or overwrites the orphaned file, existing manifests, or another
writer's result. Failed recovery attempts leave the orphan blocked. Temporary
remote staging is removed on ordinary completion/exception; a hard crash can
leave a hidden `.reverify-*` scratch directory requiring operator review.

### Safety and limits

- Use only in a trusted workspace after ensuring no uncooperative writer is
  modifying the orphan; this does not protect against hostile concurrent file
  mutation or power-loss durability guarantees.
- This costs **one fresh full-file download**. The hash prevents swapping to a
  different remote object; the GCS generation records the freshly verified one.
- Existing *manifest-present* errors remain manual-review cases. Do not
  overwrite or repair corrupt/contradictory manifests automatically.
- Stale G4c `.lock` files are **not** removed automatically. Confirm no writer
  is active before manual review; an apparently dead PID is not proof of lock
  ownership in remote/shared filesystems.
- No national NWM files are used by the offline tests. Do not run recovery on
  an already verified national dataset.

## Example (DO NOT run unless an actual orphan is identified)

```python
from streamflow_getter.nwm_bulk_recovery import recover_orphan_native_lead
from streamflow_getter.operational_nwm import ForecastConfig

receipt = recover_orphan_native_lead(
    ForecastConfig(date="2026-04-19", cycle=0, product="short_range"),
    1,
    "/path/to/directory/containing/orphan",
    expected_sha256="<verified 64-character lowercase source SHA-256>",
)
assert receipt.disposition == "recovered_after_remote_revalidation"
```

## Acceptance tests

Run `uv run --locked --extra operational pytest -q tests/test_nwm_bulk_g6c_recovery.py`.
Rerun the complete regression suite after successful Mac validation. Stage only
`src/streamflow_getter/nwm_bulk_recovery.py`,
`tests/test_nwm_bulk_g6c_recovery.py`, and this document.

The original validated `operational_nwm.py`, G4a, G4b, and G4c code remain unchanged.
