# NWM bulk G3 local storage pilot — protocol

**Status:** E2/E3 research prototype. The 18-lead NWM v3.0 source has already passed local E0 parity, but no local storage backend is selected. These scripts do not alter the `streamflow_getter` production public API, existing NWM readers, notebook, or PR #7.

## Objective

Compare, under the same local input and on the same Mac, how much disk and memory it takes to reorganize the already downloaded 2026-04-19 t00z f001–f018 `channel_rt` vectors into a query-oriented raw `(reach, lead)` integer matrix. E4–E7 query performance, true cold-cache experiments, multiple chunk configurations, Parquet and longer periods are **not part of this first pilot**.

## Source invariants

- Uses `ForecastConfig`, `inspect_native_channel_dataset`, and `validate_same_cycle`, with the existing operational version resolver and timestamp validator.
- Each source lead must have exactly matching ordered `feature_id`, version, binary CF encoding, initialization and its expected UTC valid time. The script stops before writing any new output if preflight fails.
- Reads raw `int32` directly with HDF5; preserves zeros and fill `-999900`, never converts source `streamflow` to floating point during ingestion.
- Reads at most `block_rows × number_of_leads` discharge values per stripe (plus normal HDF5/codec buffers and the ~21.2 MiB shared `feature_id` vector). Does not create a 2.8-million-entry Python dict or long-form Pandas table.
- Reopens the produced store and compares every raw integer to the original source stripes; records ordered matrix SHA-256, zero/fill counts, scientific encoding metadata, file sizes and complete marker.

## Candidates

| Name | Format | Defaults | Purpose |
|---|---|---|---|
| `memmap` | NumPy `.npy` row-major int32 memory-mapped file, plus `feature_ids.npy` | no compression | Exact array and query baseline |
| `zarr-zstd` | Zarr 3 + Blosc-Zstandard | chunk `(4096,18)`, clevel 3, shuffle | Compressed candidate |
| `zarr-lz4` | Zarr 3 + Blosc-LZ4 | chunk `(4096,18)`, clevel 1, shuffle | Compressed candidate |
| Local native NetCDF | Existing 18 files | unmodified | Reference baseline, 245.38 MiB total |

Zarr 3 codec settings follow the [current Zarr-Python array guide](https://zarr.readthedocs.io/en/main/user-guide/arrays/); their performance is **unmeasured**. A one-cycle design clips each time chunk to 18. Zarr shard sizes and Parquet are deferred candidates, not implicitly ruled out.

## Output and interpretation

- **Input (read-only):** `/Users/gonzalo/Documents/streamflow_getter/benchmarks/data/nwm.t00z.short_range.channel_rt.f001..f018.conus.nc`
- **Candidate stores:** `/Users/gonzalo/streamflow_getter_workspace/data/nwm_bulk/experiments/G3_*`
- **Trial CSV:** `/Users/gonzalo/streamflow_getter_workspace/results/nwm_bulk_benchmarks/G3/G3_E2_E3_*.csv`
- CSV reports ingestion time and **separate** full-array verification time, exact input source bytes vs persistent output bytes/object count, each child process's peak RSS (which includes library imports), cache caveat, and source Git SHA. One fresh child process per method/trial; OS filesystem cache remains uncontrolled, so repeated runs are *not* proven cold cache.
- Original NetCDF files are neither copied nor overwritten. Each experiment store gets its own directory; a crashed store remains visibly incomplete (no `_SUCCESS`) and is never automatically reused or overwritten. This is a **research experiment**, not G6 resumability.
- When interpreting results, include the independent source files if the deployment needs to retain them; compare complete retained-system footprints, not only the raw matrix bytes.

## Safe order

1. Review and commit only G2 `.py`/test/docs files, excluding `examples/*.zip` and temporary READMEs. Keep original E1 raw CSV unchanged.
2. Place new G3 ZIP inside `examples/`; inspect ZIP, extract without overwriting, run the **offline/synthetic G3 tests**.
3. Run `--formats memmap --trials 1` first. Confirm the 18-lead exact raw matrix parity and output location. Then run `--formats zarr-zstd,zarr-lz4 --trials 1` as a controlled research pilot. Repeat >=5 times per method once correctness and disk constraints have passed.
4. Do **not** select a default or commit any dataset based on this initial ingestion experiment. Next experiments E4/E5/E6 need direct single-reach, 10/1,000/10,000-reach and national-snapshot read measurements for these same stores.

## Risks/limitations

Only the f001 source object has been verified against remote GCS generation; other local lead files are locally scientifically aligned but have not been individually checked against their remote object generations. Zarr codec support on the Mac environment must be confirmed by the synthetic smoke test. `raw_flow` is a `reach × lead` matrix; time/version/encoding metadata live in the companion manifest rather than CF-compliant array encoding. No production store schema is frozen.
