# R3b — Bounded time-range retrieval of native retrospective blocks

## Scope

NWM 3.0 retrospective CONUS `streamflow` only. Uses a pinned NOAA Zarr v2
source and the existing R2a planner, R3a single-block acquisition contract,
and R2b private global-materialization contract. It does not support operational
NWM products, compare models, perform interpolations, or publish partial global
Zarr datasets.

## Time semantics and source identity

- UTC half-open range `[start, end_exclusive)`, rounded only by the R2a planner
  into all intersecting native 672-hour blocks.
- 574 historical time blocks including final 648-hour logical edge block.
- Each block includes 93 native streamflow objects + `time` + `feature_id`.
- Source pinned by NOAA's audited 14,027-byte `.zmetadata` SHA-256.
- Native source chunk hashes are recorded from the actual downloaded bytes;
  source ETag and object sizes are checked by R3a, but ETags aren't represented
  as authoritative scientific checksums.
- Source encoded as `<i4`, Zstd level 9, fill=-999900, scale factor
  0.009999999776482582 m³/s per raw integer unit.

## Planning and execution boundaries

`plan_and_preflight(fs, start, end_exclusive, blocks_dir, global_dir, ...)`
reads the source metadata; `prepare_retrospective_batch` examines local status,
skips globally imported blocks with valid receipts, and HEADs at most 4
remaining native time blocks to calculate a conservative full-object transfer
budget. It does not transfer large flow arrays.

Default plan/execute cap: 1 new block, 2 GiB source-object bytes. The user may
explicitly request up to 4 blocks and at most 8 GiB total per invocation.
`max_block_gib` individually caps each native block. Limits are checked before
executing any transfer, and R3a enforces a per-block budget again.

Execution processes one block at a time: acquire/fully verify local native
objects (R3a), then hard-link/verify their global placements (R2b). Any failure
stops the batch, retaining already verified/imported blocks. Source and global
per-block locks protect active operations; stale locks require operator review.

## Performance and space

R1b validated block 287: 653.900 MiB in 26.685 seconds. R3a validated block
288: 797.591 MiB in 31.864 seconds. Those are observed single-block results;
network and compression size may vary materially. There is no requirement to
materialize raw 6.95 GiB blocks in memory. The global store uses same-filesystem
hard links to compressed source data, not copies. Staged global store remains
hidden until R2b explicitly checks and finalizes all 574 time blocks.

## Trust level of skipped blocks

An already-imported block in global staging is skipped after its R2b receipt is
checked for source-metadata fingerprint, inventory, time index and object-hash
schema. The wording `MANIFEST_UNVERIFIED` is intentional: R3b does not rehash
hundreds of gigabytes on every preflight. It must not be represented as a fresh
scientific verification. A complete archive can be published **only** by R2b's
full-object SHA-256 finalization routine.

## Next step

Use R3b to test one new block (289) and confirm global `3/574`. R3c can add an
explicit, interruptible, long-period runner using R3b's bounded batches,
with quotas, progress journals and disk-space monitoring. No automatic 574-block
transfer in R3b. Work remains in the user's fork; no upstream pull request.
