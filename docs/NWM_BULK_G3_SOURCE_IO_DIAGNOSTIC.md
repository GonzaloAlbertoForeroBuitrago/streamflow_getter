# G3 E2 — HDF5 source-read diagnostic

**Date:** 2026-12-01/02 (user-provided experiment logs)
**Stage:** G3, follow-up to E2–E6 preliminary benchmarks
**Status:** Hypothesis to test; no production ingestion change approved.

## Evidence from verified local trials

The 18-lead NWM CONUS short-range national matrix has shape `(2,776,734, 18)` and matrix SHA-256 `53aeae3b370f7b8816934b069d35ccc8e659400b781aca43598b0cc358996099`. Existing memmap, Zarr-Zstd, and Zarr-LZ4 stores passed original integer-value parity. The small pilot reported 211.85, 32.49, and 39.41 MiB of stored data, respectively. Five-query-repeat medians (ms) were:

| Workload | memmap | Zarr-Zstd | Zarr-LZ4 |
|---|---:|---:|---:|
| 1 reach, 18 leads | 0.010 | 0.960 | 0.800 |
| 10 reaches | 0.030 | 2.600 | 2.350 |
| 1,000 reaches | 0.680 | 90.800 | 84.800 |
| 10,000 reaches | 4.000 | 109.440 | 109.730 |
| Full national snapshot | 7.390 | 105.860 | 108.930 |

These are exploratory array-access times measured *after store opening*, with uncontrolled OS cache state and a single chunk geometry. No general-purpose format winner has been established. The native NetCDF original contains non-discharge variables, so comparing its total size with discharge-only Zarr is not a like-for-like codec comparison.

## Read amplification hypothesis

HDF5 reported `streamflow` chunk shape `(2776734,)`, one chunk of approximately 10.59 MiB **uncompressed**, with a dataset chunk cache of 8 MiB. The existing benchmark reads each lead in 16,384-reach stripes. Such a source can require re-decompressing an oversized whole-vector chunk for many stripes. The approximately 56–57 s ingest/verification timings across formats may therefore primarily reflect source-read cost rather than destination-write cost. **This is a hypothesis, not yet proven.**

## Controlled exploratory methods

`benchmarks/nwm_bulk_g3_source_io.py` compares, in isolated workers:

1. `striped-default`: 16,384-reach HDF5 slices with the source's default chunk cache.
2. `striped-cached`: identical slices with a 16 MiB HDF5 cache, above this source's uncompressed chunk size.
3. `whole-vector`: one full `int32` vector (~10.59 MiB) per lead, released before the next; no entire 2D matrix in RAM.

All methods stream identical **raw int32 byte sequences** into SHA-256, and verify the same zero and missing counts. They log read time, high-water RSS, cache bytes and separate-process reproducibility. OS caches remain uncontrolled; do not interpret differences as universal cold-cache results.

### Run (from the user's Mac repository)

```bash
cd /Users/gonzalo/Documents/streamflow_getter || exit 1
uv run --locked --extra operational pytest -q tests/test_nwm_bulk_g3_source_io.py
uv run --locked --extra operational python benchmarks/nwm_bulk_g3_source_io.py --trials 3 --leads 1 --workspace /Users/gonzalo/streamflow_getter_workspace
```

If source-read parity passes and measurements support the hypothesis, inspect a bounded-memory lead-major ingest change; benchmark write and verification separately against the existing runs before modifying the production adapter. Keep the source files read-only, all experimental CSVs outside Git, and source hash and raw-array equality as hard gates.
