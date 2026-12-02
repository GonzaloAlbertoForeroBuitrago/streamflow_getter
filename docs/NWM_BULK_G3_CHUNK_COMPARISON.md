# G3 — Controlled-session chunk geometry comparison

**Scope:** Research-only local benchmark, no downloads, no modification of source NetCDF, no rewriting of G3 stores. Compares the previously validated Zarr-Zstd stores using 1,024, 4,096, and 16,384 reach rows per chunk, with 18 leads per chunk.

## Scientific prerequisites

- All candidate stores must contain a `_SUCCESS` marker and `manifest.json` with `verified=true`, `all_leads_match_contract=true`, the expected 2,776,734 × 18 shape, and the previously verified complete raw `int32` SHA-256 `53aeae3b370f7b8816934b069d35ccc8e659400b781aca43598b0cc358996099`.
- Checks actual `feature_ids.npy` ordering against the memmap baseline and enforces equality of recorded scientific contracts.
- Uses the existing `benchmarks/nwm_bulk_g3_queries.py` worker for identical sampled reach positions, exact query parity checks against memmap, and independent worker processes.
- Session alternates the three chunk sizes in a rotating/reversing order across repeats. It writes an append-recovered CSV outside the repository and prints per-query medians in milliseconds.

## Interpretation limits

OS filesystem caches are not cleared, and a single session does not establish cold-disk query latency. No full-store assembly or ingestion performance is measured; preexisting stores are reused. Single-reach sub-millisecond timings are vulnerable to scheduling noise. E4–E6 measure array extraction rather than an end-to-end public query service.

**Next gate:** Evaluate sparse reach versus national snapshot tradeoffs, then profile process memory and request overhead before locking the production store choice. Maintain existing selective readers and PR #7 unchanged.
