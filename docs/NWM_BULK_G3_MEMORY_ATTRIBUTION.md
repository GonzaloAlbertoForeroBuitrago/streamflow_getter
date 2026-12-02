# G3 — Source-memory attribution (scientific diagnostic)

**Status:** Proposed read-only diagnostic; local Mac results pending. **Date:** December 2, 2026. **Branch:** `feature/nwm-entire-network`.

## Why a second memory diagnostic?

Across two verified G3 source-only runs (3 trials each), `parallel-stripes` showed median process peak RSS ~1,064.5 MiB and `sequential-vectors` ~1,031.4–1,031.6 MiB, but one sequential trial reported 407.8 MiB. All trials passed exact per-lead raw values, missingness (1,208,772) and valid zero counts (22,902,295). In the installed `benchmarks/nwm_bulk_g3_memory.py`, **both** reading strategies first execute `audit_source_files()` using xarray before the timed scan. Its reported `resource.getrusage(...).ru_maxrss` is the **maximum over the entire process**. The resulting RSS cannot be attributed solely to the read strategy.

## New protocol

`benchmarks/nwm_bulk_g3_memory_attribution.py` compares five **fresh-process** modes, rotating order over three trials:

1. `audit-only` — full xarray scientific audit, no streamflow scan;
2. `scan-only-parallel` — HDF5 parallel stripes, no xarray audit;
3. `scan-only-sequential` — HDF5 one vector per file, no xarray audit;
4. `audit-plus-parallel` — audit followed by HDF5 parallel stripes;
5. `audit-plus-sequential` — audit followed by HDF5 sequential vectors.

Each worker records process RSS before the phase, after audit, after garbage collection, after scanning, and process-wide peak RSS. The scan modes must agree on **per-lead raw SHA-256**, missing values, and valid zeros. The script aborts if source size/mtime changes between beginning and end. Every process reads local files only and writes **CSV evidence outside Git**, never stores or source data. Operating-system page caches remain uncontrolled, and momentary peaks between RSS samples may be missed. Audit-only and scan-only modes are **diagnostics only**: never use the latter to bypass validation in the production downloader.

## Interpretation

- If audit-only peak RSS is already close to 1 GiB, optimize audit memory or separate verification work from ingestion **with a validated source identity/recovery protocol**; don't mislabel it a HDF5 read cost.
- If scan-only RSS approaches 1 GiB, inspect the actual HDF5 chunk cache and NumPy memory lifetimes.
- If memory spikes only in audit-plus-scan, examine retained allocations, allocator behavior and intermediate references.
- Do not choose a production memory budget or global HDF5 cache based on a single run or on the one 407.8 MiB result.

**Validated facts retained:** G1 23 tests; E0 exact 18-lead local CF decode parity; E1 verified remote SHA-256 and E1 repeated 10/10; G3 HDF5 source-cache improvement and three Zarr-Zstd chunk layouts, with a provisional 16,384×18 national-query default. Remote live recovery, storage cold caches, longer cycles and cross-version hydrofabric equivalence remain open.
