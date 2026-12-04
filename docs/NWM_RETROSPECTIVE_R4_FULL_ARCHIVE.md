# NWM 3.0 retrospective: complete CONUS streamflow archive

R4 adds an exact source-object inventory and a resumable full-archive command to
the existing `streamflow_getter.nwm.retrospective_bulk` package. It acquires the
remaining native compressed blocks and can publish one complete logical Zarr
dataset. It contains no model evaluation or operational-forecast merging.

## Dataset contract

| Property | Value |
| --- | --- |
| Source | `s3://noaa-nwm-retrospective-3-0-pds/CONUS/zarr/chrtout.zarr` |
| Model/domain | NWM v3.0 / CONUS |
| Product | `streamflow`, with `time` and `feature_id` coordinates |
| First timestamp | `1979-02-01T01:00:00Z` |
| Last timestamp | `2023-02-01T00:00:00Z` |
| Exclusive request end | `2023-02-01T01:00:00Z` |
| Logical shape | 385,704 hourly timestamps × 2,776,734 reaches |
| Native flow chunks | 672 hours × 30,000 reaches |
| Time blocks | 574; the final block has 648 logical hours |
| Reach chunks per block | 93 |
| On-disk flow type | Native little-endian `int32` |
| Missing value | `-999900` before decoding |
| Scale | `0.009999999776482582`, offset `0.0` |
| Decoded units | `m3 s-1` |
| Compression | Original NOAA Zstd chunks, without recompression |

The complete audited retrospective ends in February 2023. It does not provide
retrospective output through the current date. No operational values are appended.

Pinned source metadata SHA-256:

```text
88d9c32df2d869331011b0bfb89307937ab2380403760a87021409d07bb0ccb6
```

## Measured complete-archive size

A read-only audit at `2026-12-04T14:31:23Z` listed every required source object.
The audit read two small consolidated metadata documents and zero streamflow,
time-coordinate, or feature-coordinate payload objects. All 53,957 required
unique chunk keys were present: 53,382 flow chunks, 574 time chunks, and one
feature-coordinate chunk. Exact zero-byte array directory markers are ignored.

| Compressed payload | Bytes | GiB |
| --- | ---: | ---: |
| Unique chunks in the completed global Zarr | 326,617,118,362 | 304.185896 |
| All retained native blocks | 328,274,743,186 | 305.729679 |
| Remaining blocks if 287–292 are already imported | 324,292,544,405 | 302.020967 |

The remaining-block calculation uses the reported local checkpoint indices;
the audit could not inspect those local files. Execution verifies them before
new transfers. The retained native layout is larger because `feature_id/0` is
downloaded into every native block. The corresponding flow/time files in the
global dataset use hard links and do not add a second physical copy on the same
filesystem. Metadata, receipts, filesystem allocation, and temporary headroom
are additional to these compressed payload measurements.

The largest native block is block 54: 1,098,020,782 bytes (1.023 GiB). The largest
individual object is 29,185,431 bytes. A fresh inventory is made on each command
invocation. Source sizes and ETags for each new block must still match that
inventory before and during acquisition.

Source inventory JSON SHA-256 from the audit:

```text
d84cce54c902d392e65bc43cd417378b4a7c0455b97fd5d1352035d6b2387790
```

## Commands

Run these from the repository, using its locked operational dependencies.
The paths are supplied by the caller; production code contains no personal path.

```bash
uv run --locked --extra operational \
  python examples/nwm_retrospective_r4_archive.py \
    --blocks-dir "$BLOCKS" \
    --global-dir "$GLOBAL" \
    --max-source-gib 450 \
    --min-free-gib 50 \
    --max-runtime-hours 24 \
    --workers 4
```

This default performs a read-only inventory and preflight. It writes no local
files and downloads no chunk payload. Check `R4_DISK_CAPACITY=PASS` and
`R4_SOURCE_BUDGET=PASS`. The required free-space estimate includes all remaining
native payload, a temporary-block allowance, a 1 GiB small-file allowance, and
the selected reserve. For the measured remaining 568 blocks and a 50 GiB reserve,
this is approximately 353.475 GiB.

Add `--execute --finalize` to the same command to acquire all remaining blocks
and publish the complete dataset after validation. The full-archive entry point
has an explicit complete-history scope; the earlier R3c limits remain unchanged.

```bash
uv run --locked --extra operational \
  python examples/nwm_retrospective_r4_archive.py \
    --blocks-dir "$BLOCKS" \
    --global-dir "$GLOBAL" \
    --max-source-gib 450 \
    --min-free-gib 50 \
    --max-runtime-hours 24 \
    --workers 4 \
    --execute --finalize
```

The command uses one shared runner lock for its entire lifetime and the existing
bounded single-block transfer/import pipeline. No separate batch command should
write the same workspace concurrently. It verifies all previously imported
compressed-object hashes before the first new transfer, then rechecks free space
before each block. The source-byte budget is conservative payload accounting;
metadata requests, transport overhead, and any library-level retries are outside
that figure. It applies separately to each invocation.

The default 24-hour runtime is checked between blocks and before finalization.
A block or final hash scan already running can finish after that limit. A runtime
stop preserves complete checkpoints; run the same command again to continue.

## Progress, interruptions and resume

Each successful import prints its block index, global count, reserved source
payload and elapsed time. Every execution creates a unique directory under
`$GLOBAL/_archive_runs/` with a source inventory and an append-only, flushed JSONL
event journal. The per-block global receipts remain the completion authority,
including if a process stops after writing a receipt but before writing its log.

For a graceful stop after the current block, create:

```bash
touch "$GLOBAL/STOP_RETROSPECTIVE"
```

The command leaves that operator-created file in place. Remove it when ready to
resume. Ordinary exceptions stop execution and preserve prior completed data;
there is no outer loop that retries arbitrary failures indefinitely. After an
ordinary interruption, rerun the same command. Review any reported orphan or
lock conflict rather than deleting data or locks blindly. A process kill or
power loss can leave a lock requiring manual inspection.

R4 fixes a specific completed-stage recovery case: if a native block's complete
manifest was written but its directory rename was interrupted, the next run
revalidates and promotes that stage. It preserves the original manifest counters
and reports zero new downloads for that recovered block.

## Complete publication

The final public path is:

```text
$GLOBAL/nwm_v3_0_retrospective_streamflow_CONUS.zarr
```

The Zarr directory is one logical dataset. Before publication, every expected
receipt filename must match its embedded block index, all 574 block identities
must exist, and every recorded object must pass its size and SHA-256 check.
Scientific metadata, coordinate identity, final logical dimensions, codec,
scale, dtype, valid zeros and missing values are preserved. The partial staging
area is renamed to the public path only after the checks succeed.

Successful publication prints:

```text
R4_GLOBAL_COMPLETED_BLOCKS=574/574
R4_GLOBAL_PUBLISHED=True
R4_STOP_REASON=ARCHIVE_PUBLISHED
R4_FULL_ARCHIVE=PASS
```

An existing complete publication can be reverified without downloading it again.
`R4_RUN=PASS` alone means the invocation finished normally; a runtime or operator
stop may still leave the archive unpublished. `R4_FULL_ARCHIVE=PASS` identifies
the complete published result.

Existing global receipts record local SHA-256 values and pinned source metadata.
They do not store each original S3 ETag. The initial audit checks those recorded
bytes, while new acquisitions also match the fresh object inventory. Listings
are not an atomic snapshot, and ETags are object identity tokens rather than a
promise of SHA-256. The output is an assembly of verified source blocks with
recorded provenance.

## Python interface

```python
import s3fs
from streamflow_getter.nwm.retrospective_bulk import (
    ArchiveLimits,
    prepare_retrospective_archive,
    execute_retrospective_archive,
)

fs = s3fs.S3FileSystem(
    anon=True,
    skip_instance_cache=True,
    use_listings_cache=False,
    client_kwargs={"region_name": "us-east-1"},
)
preview = prepare_retrospective_archive(
    fs, blocks_dir, global_dir,
    limits=ArchiveLimits(max_source_gib=450, min_free_gib=50),
)
# Explicit acquisition call after reviewing preview:
result = execute_retrospective_archive(fs, preview, finalize=True)
```

Consumers can open the completed Zarr using standard Zarr or xarray tools. Keep
reads lazy and select time/reach subsets before loading values into memory.
The entire national matrix need not fit in RAM to create or open this dataset.

## Validation and scope

R4's offline checks cover full inventory enumeration, malformed listings,
resource gating, resume after failure, old-block corruption, changed source
identities, operator/time stops, lock conflicts, final receipt identity binding,
metadata validation, and interrupted native publication. A small integration
fixture uses real Zstd-compressed chunks and a real Zarr reopen, including partial
edge chunks and missing/zero values. The full historical payload has not been
downloaded in the development environment.

The current code is intended for the user's retrospective feature branch. It
does not create a pull request, push a repository, or contact another person.

## Source references

- [Audited NOAA source metadata](https://noaa-nwm-retrospective-3-0-pds.s3.amazonaws.com/CONUS/zarr/chrtout.zarr/.zmetadata)
- [Amazon S3 ListObjectsV2](https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListObjectsV2.html): paginated object keys, sizes and ETags.
- [s3fs source documentation](https://s3fs.readthedocs.io/en/latest/_modules/s3fs/core.html): filesystem listing, metadata and read behavior.
