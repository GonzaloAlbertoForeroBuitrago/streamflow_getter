# G3 — Source-reader memory investigation (next gate)

**Script:** `benchmarks/nwm_bulk_g3_memory.py`

**Tests:** `tests/test_nwm_bulk_g3_memory.py`
**Scope:** local source I/O only; no changes to original files, verified stores, or production readers.

## Why run this

The earlier writer reported ~1.24–1.43 GiB of process high-water RSS. It opens all 18 HDF5 sources simultaneously with a 16 MiB raw-chunk cache per source and reads 16,384-reach stripes. Each source `streamflow` vector is one gzip-compressed HDF5 chunk (10.59 MiB uncompressed) and the default 8 MiB cache was shown to cause repeated decompression. The 16 MiB cache improved full-cycle ingestion to under 0.8 s, but we have not isolated the source-reader's memory cost.

## Methods

1. `parallel-stripes`: simulate the existing writer's source-read loop, opening all 18 sources at once with the requested HDF5 cache and constructing only bounded reach-major stripe buffers.
2. `sequential-vectors`: open one HDF5 file at a time, read its complete `int32` discharge vector, hash it and close before opening the next. This is a **diagnostic** for memory, **not** a drop-in source-to-Zarr writer (which uses reach-major chunks).

Each method runs in a fresh process; the method order alternates across repetitions. They validate the same source metadata with the already-reviewed `audit_source_files`, compare **per-lead** SHA-256 fingerprints, and compare missing/valid-zero counts. Since the two methods traverse values in different orders, their overall byte streams would have different hashes: per-lead hashes avoid that error. The full-cycle counts must match E0: 1,208,772 fills and 22,902,295 valid zeros.

The output records macOS `ps` RSS checkpoints (`before_open`, `all_handles_open`, `first_stripe_read`, `last_stripe_read`, `handles_closed` or sequential equivalents), as well as process `ru_maxrss`. Memory checkpoints are sampled values, not continuous memory traces. Note that `ru_maxrss` includes metadata audit/import and earlier phases. OS file caches remain uncontrolled.

## Exact Mac commands

```bash
cd /Users/gonzalo/Documents/streamflow_getter || exit 1

uv run --locked --extra operational pytest -q tests/test_nwm_bulk_g3_memory.py

uv run --locked --extra operational python benchmarks/nwm_bulk_g3_memory.py \
  --workspace /Users/gonzalo/streamflow_getter_workspace \
  --leads 18 --trials 3 --block-rows 16384 --cache-mib 16
```

The script stores per-trial CSVs under:
`/Users/gonzalo/streamflow_getter_workspace/results/nwm_bulk_benchmarks/G3/`

**Acceptance:** `G3_SOURCE_MEMORY_PARITY=PASS`, equal per-lead hashes and counts, per-method peak RSS and checkpoint data present. Do not interpret source-only RSS as whole-ingestion RSS or recommend a new data orientation without implementing and validating a store writer.
