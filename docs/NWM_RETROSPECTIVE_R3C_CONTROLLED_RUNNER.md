# R3c — Controlled large-period retrospective acquisition

**Scope:** NOAA NWM v3.0 CONUS `chrtout.zarr`, `streamflow` (plus exact `time` and `feature_id` coordinates), UTC February 1, 1979 01:00 through February 1, 2023 00:00 inclusive. No operational NWM and no model comparison algorithms. Development stays in `feature/nwm-retrospective-bulk` in the user's fork.

## Goal

R3b can acquire up to four 28-day national blocks in one explicitly bounded command. R3c provides a **bounded repeated runner** for a requested time interval without exposing or finalizing the partially assembled global Zarr. It reuses R3b's pinned NOAA source preflight, verified native block transfer (R3a), and hard-link global import (R2b). R3c does not duplicate the downloader, decompress or recompress flow chunks, or overwrite existing source/receipts.

## Data contracts

- Source: `s3://noaa-nwm-retrospective-3-0-pds/CONUS/zarr/chrtout.zarr` pinned by consolidated-metadata SHA-256 `88d9c32df2d869331011b0bfb89307937ab2380403760a87021409d07bb0ccb6`.
- Full global matrix: `(385704, 2776734)` native `int32`, Zarr v2, Zstd level 9, source native blocks `(672, 30000)`. Last block index 573 has 648 logical hours in a 672-hour physical chunk.
- Retrospective reach order SHA-256 `ef516914c81d657c55a49e238a122e98c5dc02883533fc3ab65278718561890c`.
- Missing raw value `-999900`; valid raw zeros remain zeros; `scale_factor` `0.009999999776482582` and `add_offset=0.0`; units m³/s.
- UTC date ranges use `[start, end-exclusive)` with **hourly boundaries**, and the planner selects whole source time chunks that overlap that range.
- Exact NOAA compressed bytes are retained in the native block store, and hard-linked to **global private staging** when both directories share a filesystem. A local Zarr remains **incomplete** until all 574 blocks and every chunk SHA are checked by R2b's separate `finalize_full_retrospective()`.

## Preview versus execution

**Preview (default):** Read-only. Reads source pinned consolidated metadata, the next pending block's S3 object HEAD sizes, and local manifests. Does not GET streamflow, publish Zarr, lock a directory, or write datasets. Already imported receipts are **manifest-consistent, not rehashed** on each preview; full global SHA validation is performed only at final publication.

**Execution (`--execute`):** Revalidates source profile, acquires an exclusive R3c runner lock under the global directory, and repeatedly invokes one R3b block per iteration. Each block is separately SHA-verified and imported before moving to the next. The lock is removed after normal completion or handled Python exceptions; after process death (SIGKILL/power failure) it may persist and requires manual review. **Never automatically delete an ambiguous lock.** Do not simultaneously run the R3b CLI or R2b import/finalization on the same global staging directory.

## Resource and time limits

| Parameter | Default | Maximum | Notes |
|---|---:|---:|---|
| `--max-new-blocks` | 1 | 8 | Maximum newly imported blocks in this invocation |
| `--max-total-gib` | 2 | 16 | Full *source* bytes conservatively reserved for each selected block, even when existing bytes can be reused |
| `--max-block-gib` | 2 | 8 | Per-source-block cap inherited from R3a |
| `--max-runtime-minutes` | 20 | 240 | Checked **between** complete blocks; an in-flight block may finish after the time budget |
| `--workers` | 4 | 4 | Concurrent source objects within one block |
| `--min-free-gib` | 2 | 1024 | Additional free disk reserve beyond a complete source block plus overhead |

R3c checks for matching source/global filesystems before starting a block, and refuses insufficient disk headroom. Runtime limits are cooperative block boundaries, not process timeouts. `R3C_RUNNER=PASS` means **safe completion of the bounded invocation**, which can stop with `BLOCK_LIMIT`, `SOURCE_BUDGET_LIMIT`, `RUNTIME_LIMIT` or `REQUESTED_RANGE_COMPLETE`. These do **not** mean the entire 1979–2023 Zarr has been finished. `R3C_GLOBAL_PUBLISHED=False` is expected throughout early development.

## Example: preview with block 290 pending

```sh
uv run --locked --extra operational python examples/nwm_retrospective_r3c_runner.py \
  --start 2001-04-26T01:00:00Z \
  --end-exclusive 2001-06-21T01:00:00Z \
  --max-new-blocks 1 \
  --max-total-gib 2
```

This range selects blocks 290 and 291. Since 287–289 were already imported during R1b/R3b tests, the *first* next block should be **290**, and the dry run must print `R3C_DOWNLOAD_NOT_STARTED=PASS`. Check the actual compressed size before execution.

## Example: explicitly download **one** next block

```sh
uv run --locked --extra operational python examples/nwm_retrospective_r3c_runner.py \
  --start 2001-04-26T01:00:00Z \
  --end-exclusive 2001-06-21T01:00:00Z \
  --max-new-blocks 1 \
  --max-total-gib 2 \
  --max-runtime-minutes 20 \
  --min-free-gib 2 \
  --workers 4 \
  --execute
```

Expected upon successful live transfer: `R3C_BLOCK_IMPORTED=290`, `R3C_GLOBAL_COMPLETED_BLOCKS=4/574`, `R3C_GLOBAL_PUBLISHED=False`, `R3C_STOP_REASON=BLOCK_LIMIT`, and `R3C_RUNNER=PASS`.

## Recovery

- Existing global receipt: R3b skips its block **after schema/provenance consistency checks**, without rereading every local chunk; full global SHA scanning occurs only on final publication.
- Existing **published native block not yet global-imported**: R3a checks all compressed-object digests before import and reuses local bytes without downloading.
- Interrupted native partial block: R3a resumes only objects with intact SHA receipts; ambiguous orphans and locks fail closed.
- Interrupted R3c process: the block-level receipts remain authoritative and subsequent commands can replan; an abandoned runner lock may need manual inspection and **must not be blindly removed**.
- A failure after one completed block does not roll back that block; the next invocation skips its verified global receipt.
- Do not mutate or delete native block data while hard links in global staging still refer to those same underlying bytes.

## Performance context

R1b block 287 was 653.900 MiB in 26.685 seconds with four workers; R3a block 288 was 797.591 MiB in 31.864 seconds; R3b block 289 was 775.915 MiB. These measurements demonstrate feasibility, **not sustained archive-wide throughput**; S3 and disk behavior can vary. The completed global archive has 574 native blocks, 53,382 compressed streamflow chunks, and 574 time-coordinate chunks. Total compressed size remains an estimate until all objects are enumerated. R3c does **not** automatically retrieve 571 remaining blocks or finalize the global output.
