# NWM bulk G3 — HDF5 source-cache optimization results

**Evidence date:** December 1–2, 2026 (local benchmark logs)
**Working branch:** `feature/nwm-entire-network`
**Scope:** Research benchmarks only. Existing production readers, validated notebook, and PR #7 remain unchanged.

## 1. Scientific baseline and validation

- Model/data: NWM v3.0, CONUS `short_range`, t00z 2026-04-19, f001–f018.
- Matrix: `(2,776,734 reaches, 18 leads)`, raw `int32`, with original CF encoding and missing-value metadata preserved separately.
- Raw matrix SHA-256 (C-order reach-by-lead values): `53aeae3b370f7b8816934b069d35ccc8e659400b781aca43598b0cc358996099`.
- Full local E0 parity: 49,981,212 integer values; 1,208,772 fill values and 22,902,295 valid zeros; all matched source decoding/identity checks.
- Optimized memmap, Zarr-Zstd and Zarr-LZ4 stores each passed complete raw parity and `_SUCCESS`/manifest SHA-256 checks (`G3_OPTIMIZED_RAW_PARITY=PASS`).
- G3 HDF5 cache patch tests: 16 passed on the user's Mac. HDF5 source-I/O diagnostic (after repairing array-valued `_FillValue`): 13 passed.

## 2. Diagnosed source-I/O bottleneck

The source `streamflow` variable is one HDF5 compressed chunk of 2,776,734 `int32` values (~10.59 MiB uncompressed). The default HDF5 raw chunk cache was 8 MiB, smaller than that chunk. The original writer read 16,384-reach stripes, repeatedly touching the same compressed HDF5 chunk. The diagnostic supports repeated decompression as the dominant overhead; OS cache was not controlled.

**One-lead source read medians (three trials):**

| Method | Cache | Median (s) | Observed peak RSS (MiB) |
|---|---:|---:|---:|
| 16,384-row stripes, default | 8 MiB | 3.1130 | 739–745 |
| Same stripes, configured | 16 MiB | 0.0254 | 70.7–71.4 |
| Whole-lead vector | 8 MiB | 0.0242 | 83.9–84.5 |

All three produced identical raw SHA-256 and fill/zero counts. These are local, potentially warmed reads; no direct cold-cache claim.

## 3. Full 18-lead ingestion: before/after

Each result below represents a **single** trial per format in a separate process. The write timer includes local NetCDF source reads; the verify timer rereads source blocks and checks all target values. No throughput or cache-state winner is established.

| Format | Old write (s), 8 MiB cache | New write (s), 16 MiB cache | Old verify (s) | New verify (s) | New store (MiB) | New peak RSS (MiB) | Object count |
|---|---:|---:|---:|---:|---:|---:|---:|
| Memmap | 56.145246 | 0.555631 | 55.720049 | 0.525859 | 211.85 | 1427.02 | 4 |
| Zarr-Zstd | 57.574017 | 0.765480 | 57.354939 | 0.668588 | 32.49 | 1239.88 | 682 |
| Zarr-LZ4 | 57.375394 | 0.725234 | 57.237929 | 0.635962 | 39.41 | 1236.75 | 682 |

**Observed write-time improvements (one trial comparison):** about 101.0× (memmap), 75.2× (Zstd), and 79.1× (LZ4). The close baseline timings and large reduction across all formats corroborate source-read dominance under this workload.

**High-water RSS remains significant:** approximately 1.24–1.43 GiB per optimized worker, including Python imports, source reads, HDF5 caches, codec buffers and other process memory. These are high-water RSS values, not a direct measurement of the source-cache allocation or persistent resident footprint. Avoid claiming 16 MiB cache is an overall memory optimization.

**Optimized CSV evidence:**

`/Users/gonzalo/streamflow_getter_workspace/results/nwm_bulk_benchmarks/G3/G3_E2_E3_20261202T043302537061Z.csv`

**Source-read diagnostic evidence:**

`/Users/gonzalo/streamflow_getter_workspace/results/nwm_bulk_benchmarks/G3/G3_E2_SOURCE_IO_20261202T042827355953Z.csv`

## 4. Query-speed evidence (prior stores, 4,096-row Zarr chunks)

Five-repetition query medians measured *after store opening*, with uncontrolled OS caches:

| Query | Memmap (ms) | Zarr-Zstd (ms) | Zarr-LZ4 (ms) |
|---|---:|---:|---:|
| 1 reach, 18 leads | 0.010 | 0.960 | 0.800 |
| 10 reaches | 0.030 | 2.600 | 2.350 |
| 1,000 reaches | 0.680 | 90.800 | 84.800 |
| 10,000 reaches | 4.000 | 109.440 | 109.730 |
| National snapshot, one lead | 7.390 | 105.860 | 108.930 |

These were the original stores with the same tested `(4096,18)` Zarr layout. Optimizing source reads does not independently establish any query-time improvement. Existing `nwm_bulk_g3_queries.py` compares equal data and permits rerunning after new layouts are created.

## 5. Decision log and remaining gates

- **D11 (supported for this local source):** The G3 research writer should use an HDF5 raw chunk cache large enough to hold the source's uncompressed compressed chunk, or consider a full-vector read. A fixed 16 MiB cache was verified to resolve the observed small-stripe read penalty on this cycle. Generalize to other products only after inspecting their chunk shapes and resource limits.
- **D03/D04/D05 still open:** Memmap was faster in the tested queries; Zarr-Zstd was smaller; chunk geometry, compression, object count, high-water RSS, and long-period query workloads require further tests.
- **Next controlled G3 step:** Compare at least two Zarr chunk-row sizes (e.g. 1,024 and 16,384) against the 4,096-row baseline, preserving exact raw SHA-256 and identical query workload. Use the existing `--chunk-rows` option, repeat queries, and preserve all raw CSVs.
- **Later:** Reduce high-water memory where feasible; measure multiple independent ingestion trials, actual end-to-end query overhead and other cache states; consider sharding/object count and Parquet only when motivated by measured use cases. G4 public API is not yet implemented.

**Do not commit** national NetCDF files, generated stores, caches, or ZIP archives. Only small reproducible scripts/tests/docs belong in the repository. All observed G3 runs occurred on the user's Mac; measurements were not reproduced on a separate computer.
