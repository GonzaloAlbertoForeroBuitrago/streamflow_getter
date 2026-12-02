# G3 E4–E6 — Fixed-store chunk comparison and decision D12

**Recorded:** December 2, 2026. **Working branch:** `feature/nwm-entire-network`.
**Source:** User-run Mac terminal output and raw results file `G3_CHUNK_COMPARE_20261202T154205608301Z.csv` (located outside Git under the workspace results directory). The raw CSV should be retained unmodified.

## Verified scope

- Source: one previously verified NWM 3.0 CONUS `short_range` cycle, initialized 2026-04-19 00 UTC, 18 leads; 2,776,734 reaches.
- All compared Zarr-Zstd stores have the same validated ordered `feature_id` vector, native `int32` CF encoding and matrix SHA-256 `53aeae3b370f7b8816934b069d35ccc8e659400b781aca43598b0cc358996099`.
- Benchmarks reused existing stores; no source NetCDF re-download and no new full national store were required.
- 6 repetitions of each size, independent subprocesses, rotating/reversing chunk order. **18 worker measurements completed** with `G3_CHUNK_PARITY=PASS`. The targeted new tests reported 19 passing tests; the previously committed G0–G3 suite reported 201 passed before this comparison.

## Same-session results

Reported medians in milliseconds, lower is better:

| Query | (1024, 18) | (4096, 18) | (16384, 18) |
|---|---:|---:|---:|
| 1 reach x 18 leads | **0.7323** | 0.9216 | 1.3952 |
| 10 reaches | **2.0936** | 2.4361 | 3.3870 |
| 1,000 reaches | 121.5123 | 82.5846 | **34.4467** |
| 10,000 reaches | 375.4424 | 105.4805 | **32.2211** |
| National f001 snapshot | 376.6081 | 105.0718 | **32.5251** |

Storage sizes and object counts, as reported in the corresponding single-run ingest experiments:

| Chunk rows | Stored total | Objects | Source-read cache used |
|---|---:|---:|---:|
| 1,024 | 32.61 MiB | 2,716 | 16 MiB per native source file |
| 4,096 | 32.49 MiB | 682 | 16 MiB per native source file |
| 16,384 | 32.44 MiB | 174 | 16 MiB per native source file |

The 16,384-row store is about 3.23x faster for national snapshots than the 4,096-row store (105.0718/32.5251), about 11.58x faster than the 1,024-row store (376.6081/32.5251), and contains far fewer objects. The 1,024-row store remains faster for the smallest selections.

## Decision D12 — provisional, workload-specific

For **one 18-hour short-range cycle with reach-major matrix axes** `(reach, lead)`, carry forward **Zarr v3, Blosc Zstd, chunk shape `(16384, 18)`** as the leading compressed-store candidate for large reach batches and national snapshots. Keep shape configurable. Preserve NumPy memmap as an uncompressed latency/verification baseline; do not conflate its OS-cached access performance with compressed Zarr performance.

**Not frozen for production:** codec (Zstd vs LZ4 was not controlled at identical chunk geometry), chunk shape for other products/lead lengths, object store vs local disk performance, national snapshots across many cycles, cache temperature, and end-to-end query API latency. Source NetCDF contains additional variables, so source-file bytes are not a like-for-like discharge-only storage comparison.

## Remaining G3 gate: memory

The optimized ingestion runs still reported roughly 1.24–1.43 GiB process peak RSS. This is not a measured minimum memory requirement: source metadata audit, open HDF5 chunk caches, source-to-output buffers, Python packages and compressed-store implementations all contribute. A source-only fresh-worker diagnostic is next, followed (if necessary) by a separately tested lower-RSS writer design.

Do **not** modify existing NWM operational readers or the validated NWM–GEOGLOWS–USGS notebook. All large experimental data and raw benchmark outputs stay outside Git. Do not commit ZIP files under `examples/`.
