# R3a — Bounded native acquisition for the full-history retrospective Zarr

## Purpose and scope

The package's target product is **only** NWM 3.0 CONUS retrospective
`streamflow` from 1979-02-01 01:00 UTC to 2023-02-01 00:00 UTC. The global
result will ultimately be one logical Zarr v2 directory with a
`(385704, 2776734)` time × feature-ID matrix. Operational NWM and model
comparison are out of scope.

R0, R1 and R2a/R2b established that NOAA stores the source as native little
endian int32 Zstandard-compressed Zarr v2 chunks `(672,30000)`, organized in
574 time chunks, with exactly 93 streamflow reach-chunk objects plus a time
coordinate object and the full network feature-ID coordinate object per block.
The final time chunk contains only **648 logical hours** (the physical Zarr
chunk may contain padding). Our pinned source metadata SHA-256 is
`88d9c32df2d869331011b0bfb89307937ab2380403760a87021409d07bb0ccb6`;
ordered feature-ID SHA-256 is
`ef516914c81d657c55a49e238a122e98c5dc02883533fc3ab65278718561890c`.
Original scale `0.009999999776482582`, offset `0.0`, missing raw `-999900`,
valid zero `0`, units m³/s are preserved, not recomputed.

## Current implementation

`streamflow_getter.nwm.retrospective_bulk.acquire` provides:

- `inspect_native_time_block(fs, time_index)` — *read-only* source metadata
  and 95 S3 HEAD requests. Pins metadata SHA, scientific layout and the
  version-qualified source root; computes exact per-object byte sizes.
- `acquire_native_time_block(fs, plan, output_dir, workers=4,
  max_download_gib=2)` — opt-in transfer of exactly **one** block. Uses up to
  four workers, 1 MiB transfer buffers, a 64 MiB upper bound per source
  compressed object, disk-budget checks, source ETag/size checks before and
  after transfer, streamed SHA-256 and per-object receipts. Writes only into
  a private `.partial` block with a lock; verifies all checksums, full ordered
  feature ID coordinate, logical UTC offsets, representative decoded flow
  chunks, and local Zarr opening *before* publishing an immutable complete
  block with R1b-compatible manifest and local keys `0.<reach_chunk>`.
- `import_verified_r1b_block()` from R2b — explicit separate local-only
  hard-link import into the existing private global assembly. Changes block
  keys from `streamflow/0.N` to `streamflow/<time_index>.N` and uses
  `time/<time_index>` while keeping the original compressed bytes. Neither
  method publishes the **global** full-history `.zarr` until all 574 blocks
  pass the separate `finalize_full_retrospective()` gate.

Both source acquisition and import can be resumed using verified receipts.
Partially transferred temp objects do not count as complete. An orphan object
without its receipt, a receipt without its object, altered local bytes, or a
stale lock are deliberately **fail-closed** and require manual review. Never
blindly delete or auto-clean a lock. A Python exception may preserve a partial
block with verified objects to allow resumption. Hard-linked files must not
be modified in-place; the original and staged data share disk inodes.

No automatic 44-year multi-block runner is included in R3a. It will be added
in R3b only after a complete new national block passes live validation.

## User workflow

Save and extract the ZIP into the repository at branch
`feature/nwm-retrospective-bulk`. Then run:

```bash
uv run --locked --extra operational pytest -q \
  tests/test_nwm_retrospective_r2a_plan.py \
  tests/test_nwm_retrospective_r2b_materialize.py \
  tests/test_nwm_retrospective_r3a_acquire.py

uv run --locked --extra operational python \
  examples/nwm_retrospective_r3a_acquire.py --time-chunk 288
```

The second command is **plan-only** and retrieves only small metadata/HEAD
information. It does not download `streamflow` chunks or write local data.

After inspecting the reported compressed size and disk space, explicitly run:

```bash
uv run --locked --extra operational python \
  examples/nwm_retrospective_r3a_acquire.py \
  --time-chunk 288 --execute --workers 4 --import-global
```

The new complete block is stored in:
`~/streamflow_getter_workspace/data/nwm_retrospective/blocks/nwm30_chrtout_time_chunk_0288.zarr`.
The existing private global staging directory is:
`~/streamflow_getter_workspace/data/nwm_retrospective/global/.nwm_v3_0_retrospective_streamflow_CONUS.zarr.partial`.
If the already verified block 287 was imported before running R3a, successful
R3a import of 288 should yield `R3A_GLOBAL_COMPLETED_BLOCKS=2/574` and
`R3A_GLOBAL_PUBLISHED=False`. This is expected and **not** a completed archive.

Re-running the same `--execute --import-global` request after success will
rehash and reuse the existing block, not redownload its compressed objects.
The explicit 2 GiB per-block limit is not a total project storage limit.

## Validation and limitations

- Offline unit tests use fake byte streams and inject transfer failures,
  mismatch cases, crash/orphan cases, and final-block boundary tests. The
  actual Zstandard decoding and Zarr opening occur in Mac/live validation.
- A manifest SHA-256 is a locally computed checksum of observed source bytes,
  **not a NOAA-provided authoritative checksum**. S3 ETag and pinned NOAA
  `.zmetadata` are additional source identity checks.
- The archive is static at the verified source range. Do not append operational
  simulations to it or claim it extends past 2023-02-01.
- Do not open or share the provisional global `.partial` folder as though it
  were a completed dataset. Global output will appear only after finalization.
- Before initiating a multi-year download, R3b must add bounded batches,
  persistent progress, retry/backoff policy, resource accounting and clear
  operator recovery procedures.
