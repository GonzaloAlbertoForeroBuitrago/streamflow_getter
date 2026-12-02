# G3 E4/E5/E6 read-only query benchmark (exploratory)

**Scope.** Uses the three *previously verified* stores from the G3 E2/E3 pilot, without rewriting or downloading anything. Selects the most recently completed `_SUCCESS` store for each method; prints actual selection. Requires matching feature ID vectors, ordered ID SHA-256, matrix SHA-256, shape, and `verified` manifest claims before measuring. Existing G3 local parity (full native equality) must have passed; this benchmark compares every query result against the memmap parity-verified baseline.

**Source:** 2026-04-19 t00z, NWM v3.0, `short_range` f001-f018, 2,776,734 features. Stores live under `/Users/gonzalo/streamflow_getter_workspace/data/nwm_bulk/experiments/`; ZIP lives under the user's `/Users/gonzalo/Documents/streamflow_getter/examples/` folder. Outputs only **CSV** to `/Users/gonzalo/streamflow_getter_workspace/results/nwm_bulk_benchmarks/G3/`.

## Measurements and limits

- E4: one selected reach, complete 18-step local cycle.
- E5: randomly sampled deterministic 10, 1000, and optionally 10,000 reach IDs, preserving arbitrary request order.
- E6: full-national snapshot at f001, forcing a copy of all 2,776,734 raw int32 values (10.59 MiB).
- `seconds`: direct materialized **read** time; hash and parity validation performed afterward.
- `peak_rss_mib`: one process's maximum resident memory, including imports and manifest loading. It is not isolated query allocation.
- `cache_state`: OS filesystems may be warmed; this does **not** establish cold-cache timing, and small per-reach timings may have substantial noise. Three repetitions are preliminary; five or more provide better descriptive medians.
- Source NetCDF HDF5 chunk shapes, codec/filter and cache bytes are inspected to interpret why original native ingest+verification each took approximately 56 seconds. Chunk layout is diagnostic only; avoid attributing a bottleneck until measured.
- Query performance is distinct from ingestion; a small store need not be the fastest store. Zarr 3 + Blosc Zstd and LZ4 use the **same chunk shape** in this pilot. New chunk geometry and sharding comparisons are separate future experiments.
- No changes to `src/streamflow_getter/operational_nwm.py`, public bulk APIs, original native files, notebooks, or PR #7.

## Mac commands

```bash
cd /Users/gonzalo/Documents/streamflow_getter || exit 1
uv run --locked --extra operational --extra spatial --extra parquet --extra notebook pytest -q tests/test_nwm_bulk_g3_queries.py
uv run --locked --extra operational python benchmarks/nwm_bulk_g3_queries.py --workspace /Users/gonzalo/streamflow_getter_workspace --repeats 3 --sizes 1,10,1000 --snapshot
```

If the short run succeeds and after examining its timing distribution:

```bash
cd /Users/gonzalo/Documents/streamflow_getter || exit 1
uv run --locked --extra operational python benchmarks/nwm_bulk_g3_queries.py --workspace /Users/gonzalo/streamflow_getter_workspace --repeats 5 --sizes 1,10,1000,10000 --snapshot
```

**Status:** next experiment; no query timings are claimed yet.
