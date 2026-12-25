# Streamflow Getter — NWM Entire-Network Retrieval and Query Storage

> The original `feature/nwm-entire-network` work is preserved at [37dfda0](https://github.com/GonzaloAlbertoForeroBuitrago/streamflow_getter/commit/37dfda060e5fd8078fcfae922c8fe04ad334d2d1). Dated checkpoints below retain the names used during the experiments. See [the notebook setup](NOTEBOOK_SETUP.md) for the current checkout.

**Project execution plan | Version 1.1 | December 1, 2026**\
**Status:** G0 source and local-data audit completed; G0 design note drafted; G1 offline contracts next. Remote bulk acquisition, full-array parity, storage benchmarks, and production implementation are not completed.\
**Current development branch:** `feature/nwm-retrospective-bulk`\
**Starting revision:** `c1736f5` (tag `nwm-geoglows-usgs-notebook-2026-12-01`)\
**Code workspace:** `~/Documents/streamflow_getter`\
**Independent validation workspace:** `~/streamflow_getter_workspace/streamflow_getter`\
**Upstream:** `jameshalgren/streamflow_getter` — separate notebook/backend PR #7 (reported under review in the v1.0 plan; status not rechecked).\
**Lead:** Professor James Halgren; **development contributor:** Gonzalo Alberto Forero Buitrago.\
**Audit evidence:** Terminal outputs from December 1, 2026; local data inspected read-only at commit `c1736f5`.

> **Project rule:** This initiative adds an NWM-specific bulk retrieval and query-storage capability to the existing package. It must not modify the validated NWM–GEOGLOWS–USGS notebook, rewrite existing operational readers, duplicate the reference cache, or claim that model-comparison statistics are part of this phase. Prioritize correctness first, then measure throughput, storage and query latency before selecting defaults.

## 1. Mission, user stories and boundaries

**Mission.** Make *entire-network* NWM discharge retrieval an explicit, dependable option and build a compact, lossless, query-efficient local data representation. A later project can use these data for comparing an NWM baseline and an experimental variant by reach, USGS station, date/time window, event, peak or low-flow window; **this phase provides retrieval and selection only**, not the statistical calculations or event detection.

### User stories

1. **Full-network ingest:** As a researcher, I can select source, NWM product/domain, initialization, forecast leads or bounded time period, then acquire all `feature_id` values and discharge data without requesting every reach separately.
2. **Single-reach window:** I can retrieve a time series for one `feature_id` and `[start, end)` UTC with known provenance, without materializing the national matrix.
3. **Reach batch:** I can retrieve a time window for tens to thousands of exact `feature_id` values using a deterministic index.
4. **USGS lookup:** Where a verified/version-qualified mapping exists, I can resolve a USGS gage to a NWM reach and execute the same query; otherwise the interface reports unsupported or ambiguous mapping.
5. **National snapshot:** I can retrieve discharge for the entire network at a selected valid timestamp, respecting memory budgets and allowing streaming/chunked output.
6. **Repeatability:** Interrupted ingests can resume at a validated file/chunk boundary. A manifest explains completed, missing, corrupt and reused objects.
7. **Variant readiness:** Independent simulation identifiers and network identities prevent accidentally treating two different NWM runs or hydrofabrics as identical.

### In scope / out of scope

| In scope for this project | Deferred to later work |
|---|---|
| Operational NWM `channel_rt` / `streamflow`, initially CONUS | RMSE, bias, NSE, KGE, peak or low-flow detection |
| Explicit *entire-network* acquisition, metadata verification and source provenance | Baseline-vs-variant statistical evaluation |
| Local chunked array storage and selective time/reach reads | Building a national crosswalk across unrelated networks |
| Optional preservation of source NetCDF, cache reuse and measured ingestion | Expanding to Alaska, Hawaii, PR/VI before validation |
| USGS-to-reach lookup using existing qualified indexes | Automatic selection of hydrologically equivalent outlets |
| Query API + optional CLI and documented storage contract | GUI/new notebook, website and PyPI release |

## 2. G0 audit: verified starting point and reusable boundaries

**Verified repository state (December 1, 2026).** Working branch `feature/nwm-entire-network`; HEAD `c1736f5`, with tag `nwm-geoglows-usgs-notebook-2026-12-01`; clean `git status --short` after the targeted test run. The previous plan referenced 1,108 tests from earlier package work; **the run actually observed in this session is 115 targeted tests passed in 0.61 s**. No new bulk tests, bulk downloader, or storage benchmarks have passed yet. Previous Texas/Iowa notebook checks belong to the existing package, not this initiative.

**Environment actually reported:** macOS arm64; `uv 0.13.4`; Python `3.14.6`; xarray `2026.9.0`; Zarr `3.4.1`; Dask `2026.8.0`; s3fs `2026.9.0`. The dependency list includes Dask, s3fs, Zarr and optional `pyarrow` and `h5netcdf`. Installed codec capabilities and codec performance have **not** been verified.

### Confirmed implementation and reuse map

| Existing source | What was inspected / confirmed | Bulk decision |
|---|---|---|
| `src/streamflow_getter/operational_nwm.py`: `ForecastConfig` (153), `PRODUCT_SPECS`, `resolve_operational_source` (343) | Enforces CONUS, product/cycle/lead conventions; resolves native GCS URL and Kerchunk reference; validates forecast valid/reference times and distinct analysis t0 rules. `short_range` supports f001–f018. | **Reuse source planning and time validation**; do not duplicate schedules/URLs. |
| `operational_nwm.py`: `extract_streamflow` (443) and ID resolver | Requires a nonempty requested ID list, validates exact requested order and positive IDs, returns `dict[int, float]`, rejects nonfinite selected values. | **Do not use as the full-network array exporter.** Preserve selective-reader semantics and tests. |
| `operational_nwm.py`: `read_native_forecast` (684) | `fsspec.open(... block_size=1 MiB, cache_type="bytes")` plus `xr.open_dataset(... engine="h5netcdf")`; invokes `extract_streamflow`, then timestamps. | Reuse conventions but **not** the dict-returning path for bulk output. Full-file acquisition method remains open (E1). |
| `operational_nwm.py`: `read_kerchunk_forecast` (627), `prepare_operational_reference` | Reference filesystem and `xr.open_zarr(... zarr_format=2)` followed by selected reach extraction. Reference cache/validation are separate from model-data caching. | Preserve existing behavior; benchmark full-network Kerchunk access independently. Note **singular** `prepare_operational_reference`. |
| `operational_nwm.py`: `fetch_operational_forecast` (728) | Kerchunk-first with narrowly controlled native fallback; permission and cache errors do not all trigger fallback. | Do not change fallback classification. Bulk retrieval must define its own bounded transfer/retry policy. |
| `src/streamflow_getter/operational_versions.py`: `resolve_operational_nwm_version` (108) | Maps initialization UTC to versions using a registry, including NWM 3.0 from September 20, 2023 and NWM 3.1 from August 18, 2026 12 UTC **as encoded in this repository**. | Reuse version provenance and check against actual file metadata; do not infer network equivalence from version string alone. |
| `operational_requests.py`, `request_planning.py` | Entry points for requests and bounded operational configurations identified; full execution bodies beyond targeted source audit not comprehensively validated here. | Reuse only after inspecting call contract; never create national long-form DataFrames. |
| `reference_cache.py`, `reference_validation.py`, `operational_provenance.py`, `output.py` | Reference identity/validation and selective output conventions identified in prior inventory. | Reuse validations/provenance patterns; **new data-file/chunk manifest** must be distinct from reference JSON cache. |
| `reach_resolution.py` | Version-qualified USGS index interfaces and RouteLink compatibility functions identified. | Reuse verified station IDs as exact strings, reject ambiguous/unsupported mappings; bulk integration not tested. |
| `benchmarks/repeated_benchmark.py`, `compare_nwm_access.py` | Original benchmark includes a separate simplified `ForecastConfig` and reach-selective measurements. It is **not** the authoritative production API for products/versions. | Reuse useful timing/HTTP tracing ideas, not duplicate configuration, unvalidated timing conclusions, or in-repository bulk datasets. |

### G0 measured local dataset: L1/L2 inventory (not a performance benchmark)

| Field | Verified value / exact scope |
|---|---|
| L1 local file | `benchmarks/data/nwm.20260419/short_range/nwm.t00z.short_range.channel_rt.f001.conus.nc` |
| L1 native size | 14,324,480 bytes (13.66 MiB); full-file remote equality and source generation **not checked** |
| Native identity | NWM v3.0 from file attributes; `short_range`, `channel_rt`, CONUS; initialization 2026-04-19 00:00 UTC; f001 valid 01:00 UTC |
| Network dimensions | 2,776,734 `feature_id`; single `time` and single `reference_time` per file |
| ID quality, L1 | 2,776,734 unique positive IDs; strictly increasing; stored as `int64` |
| Ordered IDs SHA-256 | `ef516914c81d657c55a49e238a122e98c5dc02883533fc3ab65278718561890c` (SHA-256 of local NumPy `ids.tobytes()`, **not** a NetCDF-file checksum or topology guarantee) |
| L2 local candidates | 18 top-level local files `benchmarks/data/nwm.t00z.short_range.channel_rt.f001..f018.conus.nc`; all expected leads present, matching ID hashes and encoding, common initialization, valid time offsets f001–f018 |
| L2 native file total | 245.38 MiB for the 18 local NetCDF files; no downloads or timed benchmarks in this run |
| Raw discharge matrix estimate | 2,776,734 × 18 × 4 bytes = **190.66 MiB** for `int32` values alone (excludes feature IDs, metadata, masks/indexes and storage overhead) |
| Raw discharge, L1 | `int32` (10.59 MiB); `_FillValue = missing_value = -999900`, source `scale_factor` stored as `float32`, `add_offset` as `float32` 0, units `m3 s-1` |
| Observed L1 missing and zeros | 67,154 fill values; 1,267,829 **valid zeros**. Other nonfill nonzero values: 1,441,751 (their sign/range not separately audited). |
| Decode examples | xarray CF decoding produces `float64`: raw `38` → `0.3799999915063381`; raw `708` → `7.079999841749668` because the stored `float32` scale is `0.009999999776482582`. Six sampled points agreed with the raw-scale reconstruction. |
| Disk availability | 518 GiB reported free out of 926 GiB; do not infer usable project quota from free space alone. |
| Targeted regression | **115 passed in 0.61 s** across native, Kerchunk, operational configuration, series and NWM streamflow tests; entire suite not rerun here. |

**Scope of these PASS results:** ordered ID equality, selected metadata/encoding checks and timestamp offsets on the local f001–f018 set; one-file uniqueness/zero/fill counts; six decoded samples. The checks **do not** establish byte-for-byte match with remote objects, full-array scientific parity, network geometry/topology, file-level checksums, disk throughput, memory usage or remote accessibility. The dated-folder f001 and top-level f001 were not directly byte-compared.

**Key implication:** a separate *minimal* array-oriented bulk access interface is justified; the particular **acquisition transport, store format, compression, chunking and public API remain experimental**. No existing operational reader needs modification for G1. A full scientific or performance claim requires E0–E9 evidence as applicable.

## 3. Proposed data contract (G0-informed; not frozen)

**Source request identity:** `simulation_id`, `source_provider`, `domain`, `product`, resolved operational NWM version, forecast date/cycle, member (where applicable), lead and valid time, `variable`, source URI, source object generation/ETag where available. Configuration identity is **not** equivalent to content identity.

**Network identity:** native `feature_id` vector, dimension length, dtype/byte order, **ordered** SHA-256 fingerprint, NWM/hydrofabric/RouteLink revision where known, and mapping provenance. All requested file leads must pass strict ordered-ID equality before stacking; matching length, matching ID sets, and matching numerical NWM versions alone are insufficient. Ordering hash does **not** certify matching topology or spatial geometry across model variants.

**Raw discharge and scientific decoding:** source `streamflow` is scaled `int32` in the L1 file, with `_FillValue=-999900`, `missing_value=-999900`, `scale_factor=np.float32(0.01)` (actual binary value `0.009999999776482582`), `add_offset=np.float32(0.0)`, and units `m3 s-1`. Preserve the raw integers **and exact encoding metadata** as a preferred lossless baseline. Preserve valid raw zero (physical zero) distinct from missing fill. Avoid converting to `float32` or using an exact decimal 0.01 unless a **full-array, dtype-appropriate equivalence test** supports the alternative. A requested physical-unit view may use xarray-compatible CF decoding, including `NaN` for fill, while maintaining the original raw-value provenance.

**Time identity:** source `time` and `reference_time` use integer minutes since `1970-01-01 00:00:00 UTC` in the observed L1 file. Validate UTC and source reference/valid times using `ForecastConfig.validate_timestamps` or `validate_analysis_timestamps` as applicable. Never merge distinct forecast initializations into one undifferentiated valid-time series. For each cycle, preserve ordered lead and valid-time arrays.

**Primary query concept:** `raw_flow[reach_index, time_index]` with companion 1D `feature_ids`, UTC `valid_times`, `forecast_init_utc` and each lead's source identity. Physical-unit `streamflow_m3s` is an explicit decoded view. Begin with a single initialization/product/domain/simulation; catalog multiple cycles and versions externally rather than silently concatenating them.

**Store candidates to compare (not selected):**

| Candidate | Role | Validation still required |
|---|---|---|
| Native NetCDF (`channel_rt`) | Ground-truth local file baseline, optional persistent cache | Selective query speed and remote acquisition cost |
| Remote Kerchunk over NetCDF | Existing reference-based remote access | Whole-network request/byte overhead and failure/retry characteristics |
| Zarr 3 (regular chunks) | Candidate multidimensional local query store | Exact raw integer parity, object count, latency and memory |
| Zarr 3 sharded | Candidate reduction of small-file/object overhead | Availability of sharding codecs/settings in the tested lockfile and actual performance |
| Compressed Parquet partition(s) | Optional comparison/interoperable export | Shape/index and selective query cost; avoid millions of Python objects |
| `.npy` / memmap | Simple exact-value local baseline | Archive/distribution and metadata limitations |

**Partitioning policy to test:** one store per simulation/product/domain/forecast initialization with **bounded** time partitions; *not* one store per feature/reach or USGS basin. Reuse a separate USGS↔reach index without replicating national flow data. Query results must preserve requested reach order and clearly report missing/unknown/ambiguous reach mappings. No national long-form Pandas DataFrames.

## 4. Data layout candidates and benchmark variables

**Proposed workspace layout (outside Git, not yet created by this project):**

```text
~/streamflow_getter_workspace/
  data/nwm_bulk/
    native/{source}/{domain}/{product}/{forecast_date}/{cycle}/
    stores/{simulation_id}/{domain}/{product}/{forecast_date}/{cycle}/
    indexes/{network_identity}/
    manifests/{run_id}/
    experiments/{experiment_id}/
  results/nwm_bulk_benchmarks/{experiment_id}/
```

Place runtime caches, temporary downloads and datasets only in the external workspace. Put new source code, small offline synthetic fixtures, and small reviewable evidence in Git. The above is a layout candidate; avoid making directories or committing large local benchmark NetCDF files until the stage design has been accepted.

**Chunk geometry candidates, array axis order `(reach, time)`, four-byte native values:**

| Candidate | Nominal chunk | Approx. raw 4-byte chunk size | Initial query hypothesis |
|---|---:|---:|---|
| R1 | `(256, 256)` | 0.25 MiB nominal | Narrow reach batches; clip time to real cycle length |
| R2 | `(1,024, 256)` | 1 MiB nominal | Long windows/balanced initial candidate; clip time |
| R3 | `(4,096, 64)` | 1 MiB nominal | National snapshots / reach batches; clip time |
| R4 | `(16,384, 18)` | 1.125 MiB | One operational short-range cycle |
| R5 | Zarr 3 shards with multiple small chunks | Depends on shard geometry | Fewer local objects, subject to actual implementation support |

**Important correction:** the verified April 19 cycle has **18** time steps. Nominal 64/256-long time chunks are hypotheses for longer stores, **not actual chunk dimensions for this 18-step array**: experiments must clip them to 18. Benchmark bytes include metadata, indices, chunk objects, temporary files, and optional preserved native NetCDF files, not just `raw_flow.nbytes`. For the L2 source: 245.38 MiB native file total versus 190.66 MiB uncompressed discharge values only; that is not a measured compression comparison. Test supported codecs/settings (at least two where feasible) only with exact raw integer/encoding parity and a bounded memory budget.

## 5. Experimental matrix and measurement protocol

### Dataset ladder

- **L0 (next, offline synthetic):** small deterministic CF-encoded NetCDF fixtures and in-memory arrays, with shuffled/noncontiguous IDs, duplicate/invalid IDs, exact raw zero versus fill values, `float32` scale factors, UTC timing, shared valid times from different initialization cycles, source/version and network-order mismatches. Test contract behavior without remote access or a storage-format choice.
- **L1 (one existing native file):** local NWM CONUS `short_range`, April 19, 2026, cycle 00 UTC, f001, under `benchmarks/data/nwm.20260419/short_range/`. Metadata and six example decoded values have been inspected; **remote URI/generation, full decoded-array parity, full content hash and download path are pending**.
- **L2 (existing 18 local lead files):** top-level f001–f018; 2,776,734 identical ordered IDs, compatible native encoding and initialization, correct lead-to-time offsets, 245.38 MiB native total. **This validates the local cycle's alignment for experiments, not remote content parity**. Directly compare dated-folder f001 against flat f001 before reusing them interchangeably.
- **L3 (bounded multi-day):** 2–7 days or representative bounded window only after observing L1/L2 network, memory and disk costs; do not ingest an entire archive initially.
- **L4 (variant integration, deferred):** only after simulation identifiers, hydrofabric compatibility, source format and timing are documented. No model-comparison metrics in this project.

### Experiments and acceptance gates

| ID | Experiment | Methods / controls | Measurements | Required gate / status |
|---|---|---|---|---|
| E0 | Network and CF-decode parity | Compare raw vs CF-decoded xarray source; ordered IDs; source version; per-lead reference and valid UTC; full fill/zero parity; equal raw integer arrays across candidate stores | IDs/shape/dtype, masks, scale/offset, time, full-array values, hash | **Partial local samples passed**; full equality, all leads and remote identity still pending |
| E1 | Whole native-file acquisition | Existing source resolver; compare supported full-download transports and only then investigate bounded workers (1/2/4/8) | Transfer response bytes, elapsed, peak RSS, source generation, file SHA-256, retries | Atomic file publication, no truncation, deterministic recovery; **not run** |
| E2 | Streaming local ingest | Native local files → bounded NumPy/Dask I/O → candidate stores; no 2.8-million-entry dictionaries | Wall time, peak RSS, temp disk, parity, manifest | Bounded memory, complete chunk manifest; **not run** |
| E3 | Storage and codec | Retained source NetCDF vs exact raw-encoded Zarr/chunks/shards; optional Parquet/memmap | Total disk including index/metadata/object count, write time, ratio | Correctness first, then size ranking; **not run** |
| E4 | Single reach queries | One feature through 18-step L2, and bounded window where available | p50/p95 read time, bytes, peak RSS | Exact reach and time, no national materialization; **not run** |
| E5 | Reach batches | 10, 1,000, 10,000 exact IDs, chosen order and windows | Cold/warm latency, bytes, throughput | Deterministic requested order; **not run** |
| E6 | National snapshot | All 2,776,734 reaches at one L2 valid timestamp | Throughput, chunk count, peak RSS | Lazy/streaming output; no giant Pandas allocation; **not run** |
| E7 | Cache and repeated reads | Fresh-process vs repeated process; reference cache distinct from data cache | Cold/warm latency, bytes, what actually warmed | No claim that OS cache was cleared without evidence; **not run** |
| E8 | Recovery and integrity | Interrupted whole-file write, missing lead, bad generation, mismatched feature order, partial store | Manifest state, retries, hashes, cleanup | Incomplete data never published as complete; **not run** |
| E9 | Qualified USGS reach lookup | Existing exact-string gage index; incompatible, absent, ambiguous mapping | Correct cases and latency | Scientific/network safeguards unchanged; **not run** |

**Benchmark fairness:** same source object/version, reach set, time window, machine and source provider; repeat ≥5 timed trials where practical, alternate method order, record genuinely known cache states, and separate setup, network transfer, conversion, and query time. Measure elapsed using `perf_counter`, resident memory consistently, and response-body bytes separately from total on-wire traffic. Historical single-reach benchmarks are **not** proof about national workloads. Do not compare warmed local NetCDF with cold remote Kerchunk as equivalent workflows.

**Required raw benchmark CSV fields:** `experiment_id`, `run_id`, `method`, `source_uri`, `source_etag_or_generation`, `product`, `domain`, `forecast_init_utc`, `lead_start`, `lead_end`, `reach_count`, `row_or_value_count`, `input_bytes`, `transferred_response_bytes`, `stored_bytes`, `object_count`, `duration_seconds`, `peak_rss_mib`, `cache_state`, `worker_count`, `compression`, `chunk_shape`, `data_equal`, `notes`, `git_sha`, `software_versions`, `status`. Store raw repeats, not just aggregated means.

**Decision scorecard:** correctness/identity are hard gates; then repeat-query latency, total disk/object count, ingest/transfer cost, peak memory, and recoverability. Recommend a default and an optional alternative only when measurements distinguish their workloads. No unsupported general claim of "fastest" or "smallest".

## 6. Stage gates, current state and deliverables

| Stage | Work | Deliverable / acceptance condition | Status after December 1 audit |
|---|---|---|---|
| **G0** | Audit implementations, test contracts, local source metadata and network identity | `docs/NWM_BULK_DESIGN.md` draft, evidence table, reuse boundary, explicit unknowns | **Evidence completed; design draft produced separately and ready to copy into repository.** 115 targeted tests passed. |
| **G1** | Offline scientific/data contract fixtures (no network) | `tests/test_nwm_bulk_contract.py` + deterministic encoded fixtures and validation helpers; reject invalid IDs, missingness/time/identity mismatches; test both valid and failing conditions | **Next.** Keep fixtures tiny and tests independent of chosen storage. |
| G2 | Live L1 one-file download and full-array parity | Raw reproducible CSV/manifest, source generation/ETag when available, native full-file hash, atomic completion | Pending; no live bulk downloader tested |
| G3 | L2 ingest and measured storage/chunk/codec alternatives | Raw per-run CSVs, matrix of latency, size, objects, RSS, full equality and manifest completeness | Pending; choose defaults **only** after evidence |
| G4 | Implement minimal public bulk interface | `src/streamflow_getter/nwm_bulk.py` or subpackage, following G1 contract; tests plus controlled smoke | Pending; do not rewrite selective readers |
| G5 | Selective query API, optional CLI | `get_reaches`, `get_window`, `get_snapshot` or measured-equivalent names; bounded memory and exact ordering | Pending |
| G6 | Hardening, documentation and PR | Recovery suite, all existing and new tests, minimal diff, documented measured recommendations | Pending; PR #7 untouched |

**G1 sequencing clarification:** write offline reference fixtures and contract validators now; validate their behavior in isolation and keep the tests reusable. If later tests target production functions that do not yet exist, label them **expected failing/TDD** rather than claiming a passing G1 gate. Introduce the smallest real production adapter in G4, then rerun every G1 acceptance test against that adapter. This avoids circular reliance on an unimplemented API while keeping correctness first.

**Stop/reconsider triggers:** source unavailable/unauthorized, wrong source version, changed/duplicated network IDs, NetCDF/CF parity failure, excessive small-file overhead, uncontrolled memory, incomplete manifest, or storage cost without meaningful query benefit. Preserve evidence and mark a blocked gate rather than silently substituting another model dataset.

## 7. Reuse boundaries, proposed files and Git discipline

**Confirmed seam:** preserve the current selective reader's `dict[int, float]` contract, validation and Kerchunk/native fallback. Add a thin, array-oriented, native-encoding-aware bulk adapter that accepts an existing validated `ForecastConfig`, uses `resolve_operational_source` to find the exact file, and preserves source IDs/times/encoding. The bulk adapter must **not** change the existing reader behavior for selected missing values; the new bulk contract must preserve fill values instead of aborting on them.

**File-level destinations and editing anchors (not created in the local Mac repository by this plan revision):**

- `~/Documents/streamflow_getter/docs/NWM_BULK_DESIGN.md` — **G0 draft produced** with source inventory, tested L1/L2 facts, decisions, and G1 criteria; copy into this path after review.
- `~/Documents/streamflow_getter/tests/test_nwm_bulk_contract.py` — **G1 next**, tiny offline encoded NetCDF fixtures and identity/UTC/missingness contract tests; no remote network or committed huge fixtures.
- `~/Documents/streamflow_getter/src/streamflow_getter/nwm_bulk.py` — **G4, not yet created**: source reuse, bounded raw-array acquisition, manifest-aware optional storage. Start separate, do not retrofit `extract_streamflow`.
- `~/Documents/streamflow_getter/src/streamflow_getter/operational_nwm.py` — **existing, leave untouched**; reuse `ForecastConfig` (around line 153), `resolve_operational_source` (343), and timestamp validation methods. Review `read_native_forecast` (684) and `read_kerchunk_forecast` (627) as references only for G1/G2.
- `~/Documents/streamflow_getter/src/streamflow_getter/operational_versions.py` — **existing, leave untouched**; call version resolver and compare actual file metadata.
- `~/Documents/streamflow_getter/src/streamflow_getter/reference_cache.py` — keep remote reference caching separate from new native-file/chunk data manifests.
- `~/Documents/streamflow_getter/benchmarks/nwm_bulk_benchmark.py` — **G2/G3 candidate**; reuse trace/timing ideas, write large raw results outside Git.
- `~/Documents/streamflow_getter/src/streamflow_getter/cli.py` — optional `nwm-bulk` command **after** the Python API is accepted; preserve `build_parser`/`main` behavior.
- `~/Documents/streamflow_getter/docs/NWM_BULK.md` — public how-to only when a measured method exists. Do not silently alter authoritative `docs/ROADMAP.md`.

**Quick local source inspection:**

```bash
cd "$HOME/Documents/streamflow_getter" && code src/streamflow_getter/operational_nwm.py
```

**Branch discipline** · Use `feature/nwm-retrospective-bulk` for bulk retrieval work, originally rooted at `c1736f5`. Preserve tag `nwm-geoglows-usgs-notebook-2026-12-01` and separate PR #7. Make small task-focused commits only after appropriate tests. Never commit large native NetCDF/Zarr/RouteLink files, runtime caches, machine-specific paths or credentials.

## 8. Decision log — known, provisional, untested

| ID / date | Question | Evidence | Decision / status | Remaining limitation |
|---|---|---|---|---|
| **D00 / 2026-12-01** | Keep selective backend or add array seam? | Actual native/Kerchunk/`extract_streamflow` bodies, 115 passing targeted tests, L1 fill data | **Accepted architecture boundary:** keep existing reach-selective functions; design independent minimal bulk array adapter | Adapter and full-array retrieval not implemented |
| **D01 / open** | Entire-network source acquisition method | E1/E2 pending | **Open:** native whole-file, safe remote range, Kerchunk alternatives | No remote transfer, network bytes or peak RSS measured |
| **D02 / open** | Retain source NetCDF? | E2/E3/E8 pending | Open: retain / optional verified deletion | Recovery/storage costs unmeasured |
| **D03 / open** | Local store type | E3–E7 pending | Open: Zarr 3 regular/sharded, Parquet, native-only/memmap | Version support ≠ optimal method |
| **D04 / open** | Chunk geometry | E4–E6 pending | Open: R1–R5; clip to 18 time values in L2 | Query/ingest benchmarks absent |
| **D05 / open** | Compression codec | E3–E5 pending | Open: compare only lossless parity-verified options | Actual codec support and ratios unmeasured |
| **D06 / open** | Partition strategy | E2–E6 pending | Provisional: cycle/simulation partitions, not per reach | Long periods and variants not measured |
| **D07 / open** | USGS lookup | Existing qualified resolver identified; E9 pending | Reuse exact-string, version-compatible mapping | No new API end-to-end lookup tested |
| **D08 / open** | Query result type | E4–E6 pending | Prefer arrays/lazy views; exact type not frozen | Latency/memory not measured |
| **D09 / 2026-12-01** | Scientific raw representation | L1 `int32`, `float32` scale and fill; six decoded samples; L1 unique IDs | **Provisional correctness requirement:** preserve raw values, exact scale/offset, valid zero and fill separately | Full-array roundtrip parity still pending (E0) |
| **D10 / 2026-12-01** | Can local 18-lead arrays align by index? | G0.3 identical ordered feature hashes and timestamp offsets | **Accepted for local L2 planning only:** align by validated exact ordered IDs | Not source-file checksum, remote parity or hydrofabric geometry equality |

Every accepted performance decision must cite raw benchmark trials, source object revision, Git SHA, workload, machine/software and residual limitations. Do not treat measured L1 counts, installed package versions or historic reach-selective timings as evidence of a fastest store.

## 9. Flowchart — evidence-driven execution

```mermaid
flowchart TD
    A[Completed G0 audit: existing readers are reach-selective] --> B[Minimal new array I/O seam; do not modify current readers]
    B --> C[G1 offline raw-CF and identity contract tests]
    C --> D{Contract/fixture gates pass?}
    D -- No --> E[Document and correct failing case]
    E --> C
    D -- Yes --> F[G2 E0/E1 full L1 source-parity and download tests]
    F --> G{Exact value/timing/identity and atomic file OK?}
    G -- No --> H[Block, retain evidence, correct retrieval]
    H --> F
    G -- Yes --> I[G3 L2 native-to-store benchmark]
    I --> J[Compare exact raw NetCDF Zarr Parquet candidates]
    J --> K{Lossless and bounded memory?}
    K -- No --> L[Reject or retune chunk/codec]
    L --> J
    K -- Yes --> M[Measure reach batch window and snapshot queries]
    M --> N[G4/G5 finalize API and optional CLI]
    N --> O[G6 recovery full regressions minimal PR]
```

This workflow includes explicit correctness gates. Source acquisition, storage performance and public API choices remain subject to the documented experiments.

## 10. Project continuation — checked results and next exact actions

- [x] Confirmed branch `feature/nwm-entire-network`, HEAD `c1736f5`, base/tag and clean Git.
- [x] Read actual `ForecastConfig`, source/reader/extraction/version implementations and focused test contracts.
- [x] Inspected L1 native file attributes/encoding/ID uniqueness/missing and zero counts; checked six CF decoded examples.
- [x] Confirmed 18 local L2 candidate files with identical ordered ID hashes, initialization, encoding and lead-time offsets; measured 245.38 MiB.
- [x] Recorded 518 GiB free disk at audit (not a performance budget guarantee).
- [x] Ran focused regression suite: **115 passed in 0.61 s**; confirmed clean Git after tests.
- [x] Drafted G0 decision note `docs/NWM_BULK_DESIGN.md` outside the Mac repo, ready for placement.
- [ ] Add revised plan and G0 design note to local Mac repository, inspect Git diff and commit only after reviewing the docs.
- [ ] **Next G1:** create tiny offline L0 fixtures and passing contract/validator tests for IDs, missingness, original `float32` scale, UTC and cross-cycle incompatibility; then test against production adapter when implemented.
- [ ] Cross-check dated L1 f001 vs flat f001 by whole-file SHA-256, and verify full-array decode/missingness (E0).
- [ ] **G2 later:** obtain source generation/ETag and evaluate an atomic native one-file transfer (E1); record raw benchmark results outside Git.
- [ ] **G3 later:** compare storage layout and actual queries on verified L2; mark all untested options **open**.

**G1 read-only entry point for the Mac environment:**

```bash
cd "$HOME/Documents/streamflow_getter" || exit 1
git status --short
git branch --show-current
uv run --locked --extra operational --extra spatial --extra parquet --extra notebook \
  pytest -q tests/test_operational_native.py tests/test_operational_kerchunk.py \
  tests/test_operational_nwm.py tests/test_operational_series.py tests/test_nwm_streamflow.py
```

**Next action:** place the G0 design note in `docs/`, then develop the offline G1 contract on the dedicated branch. No live national download, notebook rewrite, or performance claim is authorized by an audit alone.

## 11. Sources, provenance and revision policy

- **G0 evidence:** December 1, 2026 local source/NetCDF/Git/test terminal logs at `c1736f5`. **No independent remote-object verification** is claimed.
- NOAA, *About National Water Model*: https://water.noaa.gov/about/nwm (model background, not a substitute for file metadata).
- Zarr-Python, *Optimizing performance*: https://zarr.readthedocs.io/en/main/user-guide/performance/ (design reference, not benchmark evidence).
- **Authoritative roadmap:** `docs/ROADMAP.md` in `jameshalgren/streamflow_getter` (unchanged).

**Revision record:** v1.0 specified project scope; **v1.1 (December 1, 2026)** incorporates inspected G0 source contracts, actual local L1/L2 data, precise CF encoding and missingness, 115 passing targeted tests, corrected reuse boundaries and G1 next steps. Remote and storage decisions remain open.

**Revision policy:** retain raw experiment rows, source identity/version/ordering fingerprints and tested revisions. Update decisions after every gate. Never claim performance superiority or full scientific parity without controlled evidence.
