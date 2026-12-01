# Streamflow Getter — NWM Bulk Retrieval: G0 Technical Decision Note

**Status:** G0 architecture and local data audit completed; G1 offline data contracts next  
**Date:** December 1, 2026  
**Branch / baseline:** `feature/nwm-entire-network` / `c1736f5`  
**Target repository destination:** `~/Documents/streamflow_getter/docs/NWM_BULK_DESIGN.md`  
**Authority:** Project plan v1.1; existing `docs/ROADMAP.md` remains authoritative.

## 1. Scope of the decision

We need a full-network NWM CONUS `channel_rt`/`streamflow` acquisition layer, with lossless local representation and subsequent selective reach, station, window and snapshot queries. This phase does **not** include statistical evaluation, cross-network hydrological equivalence, a GUI, a new notebook or PyPI publishing. Keep the validated NWM–GEOGLOWS–USGS notebook and unrelated PR #7 unchanged.

**Accepted D00 design boundary:** Keep `extract_streamflow`, `read_native_forecast`, `read_kerchunk_forecast`, `fetch_operational_forecast` and existing public selective-reader contracts unchanged. A separate, thin, array-based bulk I/O layer is justified. Its source transport and storage backend are **not chosen** and must be benchmarked.

## 2. Existing code to reuse and not duplicate

| Existing code | Verified behavior or useful role | Bulk action |
|---|---|---|
| `src/streamflow_getter/operational_nwm.py:ForecastConfig` | CONUS-only, product/cycle/lead validation; `short_range` f001–f018; source URL and reference paths; forecast and analysis UTC validation | Reuse source and time model |
| `resolve_operational_source(config, hour)` | Returns product/file/native URL/reference path/lead identity | Reuse; no new URL templates |
| `extract_streamflow(ds, reach_ids)` | Requires selected positive IDs and returns a dict; selected nonfinite values raise | Leave unchanged; not a bulk iterator |
| `read_native_forecast`, `read_kerchunk_forecast` | Read one forecast then extract selected IDs; Kerchunk path opens `zarr_format=2`; native uses fsspec/h5netcdf | Benchmark underlying paths, avoid expanding dict return for 2.8M reaches |
| `fetch_operational_forecast` | Controls Kerchunk-first fallback and error classification | Do not modify for bulk |
| `operational_versions.py:resolve_operational_nwm_version` | Derives expected version from initialization (3.0 at April 2026; registry has later transitions) | Check against native file attrs; version alone is not a hydrofabric fingerprint |
| `reach_resolution.py` | Qualified USGS-to-reach index and RouteLink compatibility | Reuse for later E9; preserve exact string station IDs |
| `reference_cache.py` / provenance tools | Reference identity, freshness and selective-run provenance patterns | New data/chunk manifest distinct from reference cache |
| Existing `benchmarks/` | Local files and timing/HTTP tracing precedent | Borrow measurement approach, not its simplified independent `ForecastConfig` |

The production interface should accept a validated `ForecastConfig` and request exact lead(s), resolve source identities, and return a bounded-memory raw-array or streaming/chunked representation **without** materializing national Python dictionaries or Pandas tables.

## 3. Local L1/L2 evidence and scientific invariants

- **Source:** NWM v3.0 `short_range` CONUS `channel_rt`, 2026-04-19 t00z. L1 local dated path: `benchmarks/data/nwm.20260419/short_range/nwm.t00z.short_range.channel_rt.f001.conus.nc`; size **14,324,480 bytes (13.66 MiB)**.
- **Network:** **2,776,734** `int64` feature IDs, positive, unique, strictly increasing in L1. Ordered-ID NumPy-byte SHA-256: `ef516914c81d657c55a49e238a122e98c5dc02883533fc3ab65278718561890c`.
- **L2 local cycle:** top-level f001–f018 files have identical ordered-ID fingerprints, source initialization, compatible encoding and 18 expected hourly valid times; **245.38 MiB** in native files. This is an **alignment/metadata** pass, not complete values/remote-object integrity.
- **Streamflow raw values (f001):** `int32`, `_FillValue=missing_value=-999900`, `scale_factor` stored as binary `float32(0.01)` (actual decimal `0.009999999776482582`), `add_offset=float32(0)`, units `m3 s-1`. **67,154** missing fill values and **1,267,829** valid zeros. Six sampled raw-to-CF decoded values matched xarray (`float64`), including `raw 708 → 7.079999841749668`.
- **Time encoding:** one `time` and `reference_time` per source file, integer minutes since 1970-01-01 00:00:00 UTC; April 19 f001 valid 01:00 UTC and reference 00:00 UTC.
- **Size baseline:** one raw f001 discharge vector is **10.59 MiB**; 18 raw vectors are **190.66 MiB** before IDs, masks, indices, metadata and storage overhead. Network ID vector `int64` alone is **21.18 MiB**; do not mistake these sizes for benchmark compression ratios.
- **Regression:** **115 targeted tests passed in 0.61 s** on local commit `c1736f5`, with clean Git afterward. No new bulk tests were run.

**Critical data rule:** distinguish missing fill from valid zero. Preserve exact raw values and the original scale/offset dtype and numeric bits. `float32(0.01)` is not an exact 0.01; converting raw values to float32 or hard-coding a decimal can lose xarray-compatible decoded parity. Check complete-array equality before accepting a conversion.

**Identity rule:** identical ID arrays and ordering do not prove same hydrofabric topology across model versions or experimental variants. Fingerprint each file/network and retain mapping provenance. Do not flatten different cycles that share a valid time.

## 4. G1 offline contract matrix (next)

Create `~/Documents/streamflow_getter/tests/test_nwm_bulk_contract.py` with tiny deterministic, fully offline fixtures and **actual assertions against a small validation/contract helper**, not merely tests that restate NumPy behavior. Scope these before an operational downloader exists:

| Fixture/test | Expected contract |
|---|---|
| Shuffled, noncontiguous positive IDs | Exact native order retained; selected reach queries later return requested order |
| Duplicate/zero/negative/noninteger IDs | Reject as invalid (separate policy for unknown ID) |
| Same ID count but changed order | Reject stacking unless exact ordered arrays agree |
| Source version / network identity mismatch | Reject or explicitly partition; never silently merge |
| Raw zero and fill `-999900` | Raw zero preserved, fill flagged missing; neither is reinterpreted |
| `float32` scale/offset with `int32` | Preserve binary scale and xarray-compatible decoded view; raw roundtrip exact |
| Correct forecast UTC cycle and lead | Expected reference UTC and valid UTC; analysis t0 handled by existing separate rules |
| Two cycles with identical valid time | Keep both initializations distinct, no silent overwrite |
| Actual source with missing/invalid metadata | Fail explicitly instead of guessing encoding or network version |
| Bounded read and non-materialization | In later G2/G4 tests, ensure no full national dict/Pandas table is built |

The small G1 reference helper should be source-independent and testable with synthetic xarray/netCDF, not a transport-specific implementation. It may remain private until G4. If production-facing TDD tests target an API that does not yet exist, record those as **expected failures**, never as passing acceptance evidence.

## 5. Stage-gate constraints and open decisions

- **G1:** offline contract validators and synthetic fixture tests; no real remote access.
- **G2/E0–E1:** confirm dated/f001 versus flat/f001 byte hashes, whole-file raw/decoded equality, remote source generation or ETag when available; measure a single complete-file transfer with atomic publication and restart behavior.
- **G3/E2–E7:** use verified local f001–f018 to compare retained native NetCDF, supported Zarr 3 regular/sharded chunks, optionally Parquet/memmap. Measure query latency, full store disk/object count, ingestion time, peak RSS and cache states with raw per-run CSVs. **Do not select storage or chunk geometry before this evidence.**
- **G4/G5:** add minimal `src/streamflow_getter/nwm_bulk.py`, source-aware manifest and selective query API, and optional CLI only after the Python interface is accepted.
- **G6:** recovery, repeatability, exact source/version reconciliation, complete existing regression suite, narrow diff, focused PR, no committed data or credentials.

**Open:** D01 acquisition path; D02 source NetCDF retention; D03 storage; D04 chunks; D05 codec; D06 partitions; D07 USGS integration; D08 query result type. **Provisionally fixed:** D00 independent bulk adapter boundary, D09 raw scientific encoding requirement, D10 local L2 order alignment for this specific cycle.

## 6. Reproducible first local actions

```bash
cd "$HOME/Documents/streamflow_getter" || exit 1
git status --short
git branch --show-current
# Before treating the two f001 paths as interchangeable, compare bytes:
shasum -a 256 \
  benchmarks/data/nwm.20260419/short_range/nwm.t00z.short_range.channel_rt.f001.conus.nc \
  benchmarks/data/nwm.t00z.short_range.channel_rt.f001.conus.nc
# Once the docs and offline G1 tests are copied locally, run targeted checks:
uv run --locked --extra operational --extra spatial --extra parquet --extra notebook \
  pytest -q tests/test_nwm_bulk_contract.py
```

**Provenance:** Based on local source code and user-provided read-only terminal evidence from December 1, 2026. No independent remote-source verification, full-data scientific parity, network throughput, memory or compression results are claimed. The v1.1 plan supersedes the earlier symbol-inventory-only conclusions; `docs/ROADMAP.md` remains untouched.
