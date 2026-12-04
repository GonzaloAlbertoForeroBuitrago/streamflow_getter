# R2b — One continuous retrospective Zarr (global assembly foundation)

## Purpose and status

R2b turns previously **published and verified** one-time-chunk R1b-style
native Zarr datasets into time slices of **one global NWM v3.0 CONUS**
`streamflow` Zarr. The deliverable **after all blocks are acquired** is one
logical dataset, not 574 unrelated datasets:

`nwm_v3_0_retrospective_streamflow_CONUS.zarr`

- Source: `s3://noaa-nwm-retrospective-3-0-pds/CONUS/zarr/chrtout.zarr`
- Variable: `streamflow`, preserved native little-endian `int32` Zstd bytes;
  encoding `scale_factor=0.009999999776482582`, `add_offset=0`,
  `_FillValue=-999900` (zero is valid).
- Coordinates: `time`, `feature_id`; continuous dimension shape
  `[385704, 2776734]` from 1979-02-01 01:00 through 2023-02-01 00:00 UTC.
- Original native Zarr chunk `(672,30000)`. Source global chunk keys are
  `streamflow/<time_chunk>.<reach_chunk>`; R1b block has local `0.<reach_chunk>`.
- Retrospective 3.0 ordered feature-ID SHA-256:
  `ef516914c81d657c55a49e238a122e98c5dc02883533fc3ab65278718561890c`.
- Source consolidated `.zmetadata` SHA-256:
  `88d9c32df2d869331011b0bfb89307937ab2380403760a87021409d07bb0ccb6`.

R2b is **local-only**. It cannot yet download all 574 time blocks. R3 will
provide a production source-acquisition pipeline. R2b accepts existing
R1b-style verified blocks including the previously downloaded chunk 287.

## Native-byte import and incomplete-state protection

Before importing a block, R2b:

1. Checks the source block's signed-off R1b manifest, each per-object receipt,
   and rehashes every compressed source chunk against its recorded SHA-256.
2. Revalidates time offsets, source metadata, and the complete ordered
   feature-ID SHA-256 (using bounded coordinate decompression).
3. Builds the proposed global full-timeline metadata, but saves it as
   `_planned_zmetadata.json` *inside private staging*.
4. Uses **hard links** to the already-verified compressed objects. The data
   are not downloaded, decompressed, recompressed, or duplicated at import.
   For R1b source chunk 287, local `streamflow/0.46` becomes global
   `streamflow/287.46`; `time/0` becomes global `time/287`.
5. Publishes a block receipt only after all links pass a rehash scan.

Temporary staging directory:

`.<global-zarr-name>.partial/`

A lock directory `.<global-zarr-name>.lock/` prevents two cooperating writers.
A stale lock is deliberately **not auto-removed**. Orphaned but matching
hardlinks in the private stage can be reverified and reused on the next import.
No `.zmetadata` or public `.zarr` path is written until full completion.

**Important hardlink limitation:** The source R1b store and global staging
must be on the same physical filesystem; the files share inode data until
further separated. Do not edit either dataset in place. Deleting a source
pathname does not delete the shared bytes while links remain; modifying the
source in place *would* modify the staged content. Finalization rehashes all
objects before publication. In R3, downloading source objects directly into
private global staging avoids long-term aliases for most blocks.

## Publication gate

`finalize_full_retrospective(output_dir)` is a distinct, explicit operation.
It rejects any missing/extra time-chunk receipt, rechecks all 574 blocks and
all their compressed object hashes, checks network consistency and encoding,
then writes global consolidated Zarr v2 metadata and a complete manifest.
Only after these steps does the directory become the public `.zarr` output.
A final partial time chunk has 648 valid hours (physical chunk 672 hours).

All current R1b data are *one block* (287/573 index), so R2b integration
should report **1/574 blocks staged and no published output**.
This is correct and intentional.

## Scope limitations

- R2b does not download or remotely revalidate NOAA objects; it verifies the
  local R1b per-object receipts/hashes and pinned source identity, not an
  independent NOAA-issued cryptographic checksum for every remote chunk.
- R1b is still a pilot and does not support acquisition of the final partial
  source time chunk. R3 must support all time chunks and interruption recovery.
- Only complete 1979–2023 materialization can be published with these APIs.
  Arbitrary date-window publication would need a separate contract.
- This implementation is neither model comparison code nor operational NWM.
- R2b's offline tests use small synthetic arrays; a live Mac integration with
  the already downloaded R1b block is required before a Git commit.

## Intended final use

When **574/574** verified blocks are assembled and published:

```python
import xarray as xr

with xr.open_zarr(
    "/path/to/nwm_v3_0_retrospective_streamflow_CONUS.zarr",
    consolidated=True,
    chunks="auto",
) as ds:
    assert ds.streamflow.dims == ("time", "feature_id")
    print(ds.streamflow.shape)  # (385704, 2776734)
    print(ds.time.values[[0, -1]])
```

Opening the completed archive is lazy and does not require materializing
approximately 3.90 TiB of raw discharge in RAM. This example is for the
**future completed output**, not the current private one-block staging area.
