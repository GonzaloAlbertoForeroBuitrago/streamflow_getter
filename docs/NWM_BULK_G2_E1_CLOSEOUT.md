# NWM bulk G2/E1: repeated acquisition evidence and recovery test boundary

**Experiment:** E1 repeated full-file acquisition of operational NWM v3.0 `short_range`, CONUS, `channel_rt`, 2026-04-19 t00z f001.
**Evidence from user-run Mac command:** `E1_REPEATED=PASS` (December 2, 2026 UTC).
**Existing Git baseline:** `7688316` (G0 design and G1 scientific contracts).

## Scope and source identity

- Source: `https://storage.googleapis.com/national-water-model/nwm.20260419/short_range/nwm.t00z.short_range.channel_rt.f001.conus.nc`
- Generation: `1776563247086166`; ETag: `"1593a9a2193760b4f0dbe0887679f15d"`.
- File: 14,324,480 bytes (13.66 MiB), SHA-256 `866bb0f5427c415a7e471525385a711ac5f8ba1613d91bd07a33cc28581596f7`.
- 2,776,734 reaches, `int32` CF-encoded discharge. The 18 local leads have passed E0 full raw-to-CF numerical parity (49,981,212 values), but only this f001 object has been remotely SHA-256 verified.
- Repeated CSV: `/Users/gonzalo/streamflow_getter_workspace/results/nwm_bulk_benchmarks/E1/E1_compare_20261202T040002432000Z.csv`
- Total fetched response bodies: 10 x 14,324,480 = 143,244,800 bytes (136.61 MiB), excluding HTTP/TLS overhead.

## Measurements (five successful trials per method)

| Method | Success | Median seconds | Mean seconds | Min–max seconds | Process peak RSS (observed range) |
|---|---:|---:|---:|---:|---:|
| urllib sequential full-file stream | 5/5 | 0.671335 | 0.792433 | 0.644494–1.058812 | 37.8–39.91 MiB |
| fsspec HTTP stream, `block_size=0` | 5/5 | 0.838795 | 0.832598 | 0.734167–0.948032 | 49.80–52.28 MiB |

- Both methods verified content SHA-256 against the same local baseline; pre/post HEAD metadata were stable.
- urllib's median was about 20% shorter, but its higher variability and close means mean we **cannot** claim general superiority from five trials. The comparisons did not evaluate Kerchunk, cached range reads, total on-wire bytes, OS/CDN cold-cache isolation, or multi-file concurrency.
- Peak RSS represents each spawned Python process, including interpreter/library overhead; it is not incremental memory used solely for download buffers.
- **Data-record caveat:** The original repeated E1 CSV reported temporary bytes as `stored_bytes`, despite deleting those temporary files. The benchmark code has subsequently been corrected to report zero retained bytes. The original CSV remains unchanged as historical experimental evidence.

## Recovery / publication boundary

`benchmarks/nwm_bulk_e1_atomic.py` is an **offline benchmark harness**, not a production downloader. It verifies a complete stream's byte count and SHA-256, fsyncs a temp file, publishes using same-directory no-clobber hard links, and cleans temporary files on failure. Tests cover truncated, oversized, corrupt and interrupted streams, pre-existing files, publication failures and concurrent same/different-content publishers. No network access is involved.

**Still open:** live interrupted HTTP transfer/restart, source generation preconditions on every transport, persistent manifest recovery, repeated runs across multiple NWM cycles/products, and the production API implementation (G4). The G2 success here supports moving to *local G3 storage benchmarks*, not declaring recovery/restart universally solved.

## Immediate next gates

1. Run new offline E1 publication/recovery tests together with the 146 previously passing focused tests.
2. Fix misleading E1 CSV field for future runs and documentation formatting, then commit intended code/tests/docs only, excluding downloaded ZIPs, `.nc`, and benchmark result CSVs.
3. Run G3 E2–E7 storage and selective-read benchmarks on the **existing, verified local 18-lead files**, keeping results outside Git. Do not freeze Zarr/Parquet/chunk defaults before parity and benchmark results.
