# NWM bulk — G1 / E0 / E1 evidence ledger

- **Date:** December 1, 2026
- **Repository:** `/Users/gonzalo/Documents/streamflow_getter`
- **Branch:** `feature/nwm-entire-network`
- **Scientific-contract commit:** `7688316` (parent baseline: `c1736f5`)

## Completed observations

- **G1 offline contract:** 23/23 tests passed (0.41 s); the combined targeted regression suite passed **138/138** (0.67 s). This is a targeted suite, not the entire repository test suite.
- **E0 local scientific parity:** April 19, 2026, short-range cycle t00z, leads f001–f018. Full-array raw-to-CF decoding matched xarray for **49,981,212** discharge values. **1,208,772** raw fill values and **22,902,295** valid raw zeros were accounted for; UTC forecast timestamps and exact feature-ID order matched across leads.
- **Dated vs flat L1 local file:** identical full-file SHA-256 `866bb0f5427c415a7e471525385a711ac5f8ba1613d91bd07a33cc28581596f7`.
- **E1 first remote complete-file acquisition:** Google Cloud Storage source `https://storage.googleapis.com/national-water-model/nwm.20260419/short_range/nwm.t00z.short_range.channel_rt.f001.conus.nc`; response body **14,324,480 bytes**, full-file SHA-256 identical to the verified local source, process elapsed **1.2422 s**, peak process RSS **47.86 MiB**, source ETag `"1593a9a2193760b4f0dbe0887679f15d"`, object generation `1776563247086166`. File published atomically at `/Users/gonzalo/streamflow_getter_workspace/data/nwm_bulk/native/gcs/conus/short_range/2026-04-19/t00z/nwm.t00z.short_range.channel_rt.f001.conus.nc`. Raw CSV: `/Users/gonzalo/streamflow_getter_workspace/results/nwm_bulk_benchmarks/E1/E1_20261201T234208714985Z.csv`.
- **Git:** documentation, contract module and contract tests committed as `7688316`; `README_G1.md` and `examples/STREAMFLOW_GETTER_NWM_BULK_G1_STARTER.zip` remain untracked. `git diff --cached --check` warned of trailing Markdown whitespace before the commit; cleanup is recommended in a follow-up change.

## Conclusions and limitations

G1 is accepted for its offline validator scope. E0 verifies exact local full-array CF-decoding parity and source-file alignment, **not** a new storage backend or full remote cycle. E1 establishes one successful remotely acquired complete file with a known GCS object generation and matching SHA-256. **G2 is not yet a completed performance/recovery gate:** the single 1.2422-second transfer must not be described as a repeatable throughput estimate, and neither cold-cache behavior nor on-wire traffic were measured. A subsequent source-stable alternating repeated transport comparison and interrupted/restarted transfer test are needed.

## Next evidence

Run `benchmarks/nwm_bulk_e1_repeated.py` for five alternating repetitions of streaming `urllib` and streaming `fsspec`, each in its own process with a full SHA-256 comparison against the L1 baseline. Results must be written outside Git. Then test simulated interrupted downloads and a safe retry/resume policy before choosing the production acquisition method.
