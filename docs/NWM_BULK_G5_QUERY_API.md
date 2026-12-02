# G5 — Verified NWM Bulk Zarr Read/Query Interface (initial increment)

**Project:** Streamflow Getter NWM Entire-Network Retrieval\
**Branch:** `feature/nwm-entire-network`\
**Baseline:** G4b committed at `e7cc6a6`; G4c committed at `8379b78` and validated against the complete 18-lead NWM national matrix.\
**Scope:** read-only query API for a single **VERIFIED** G4c Zarr 3 Zstd store. This is not a USGS mapping API or multi-cycle archive catalog.

## Input verified by prior stage

- `cycle_f001_f018.manifest.json`: G4b successfully verified all 18 April 19, 2026, 00Z CONUS short-range native NWM 3.0 source files and reused them as a complete cycle.
- G4c published `zarr-zstd-16384` in the external workspace, and its second run reported `reused_verified_store`. Full raw (reach, lead) `int32` matrix SHA-256: `53aeae3b370f7b8816934b069d35ccc8e659400b781aca43598b0cc358996099`.
- Observed NWM reach IDs: 2,776,734; lead hours f001–f018. Raw missing is `-999900`; valid zero is raw `0`; source scale factor is a **float32** approximation of 0.01.

These are local validated findings for one cycle. They do not validate all operational NWM products, other hydrofabrics, or production-scale query throughput.

## Added file: `src/streamflow_getter/nwm_bulk_query.py`

`open_verified_nwm_store(store_path, *, verify_full_matrix=False, block_rows=16384)`:

- Rejects absent completion marker, wrong schema/status, incompatible version, invalid times, incorrect native ID fingerprint, mismatched Zarr shape/dtype/chunks, malformed source encoding and per-lead provenance.
- Opens Zarr **read-only**; no native source/HTTP access and no data modification.
- Default fast-open validates metadata and all ID bytes. It **does not re-read all 49.98 million discharge values**; G4c established that parity at publication. Set `verify_full_matrix=True` for a fresh raw checksum + missing/zero audit.
- The manifest/marker are local evidence, not a cryptographically signed guarantee. No process can guarantee integrity against concurrent external mutation without an immutable store.

`reader.get_reaches(feature_ids, *, lead_hours=None, raw=False)`:

- Returns `ReachQueryResult` (`values` shape `(requested reaches, selected leads)`), with explicit `feature_ids`, `lead_hours`, valid UTC timestamps and units.
- Validates exact positive integer reach IDs; preserves **requested** reach and lead order; rejects duplicate/unknown IDs.
- `raw=True` returns native `int32`, including fill value. `raw=False` returns `float64` m³/s with exact source scale/offset and `NaN` where raw equals fill. Raw zero remains 0.0.
- For the tested sorted network, uses `searchsorted` without a 2.8-million-entry Python dict; also supports unsorted native ID order via a NumPy search permutation.

`reader.get_window(feature_ids, start_utc, end_utc, *, raw=False)`:

- Half-open **[start, end)** window; timestamps must contain an explicit UTC offset (`Z` or `+/-HH:MM`); timezone-offset inputs are normalized to UTC.
- The returned times belong to **one forecast initialization**. Distinct cycles with the same valid time remain separate stores.

`reader.get_snapshot(valid_time_utc, *, block_rows=16384, raw=False)`:

- Returns an iterator of `SnapshotChunk` objects in native-network order, each with bounded reach count and one valid UTC timestamp. Does **not** return a 2.8-million-row Pandas DataFrame.
- Rejects unknown/naive/off-minute valid timestamps. Iterate blocks to traverse the national snapshot without materializing all reaches at once.

## Known limits and acceptance

- Tested operational scope: **CONUS `short_range` f001–f018** only; no analysis t0, no medium/long ensemble, no additional forecast cycles in one store.
- No USGS gage resolution in this initial G5 increment. Integrate the existing version-qualified `reach_resolution.py` mapping later, after confirming mapping compatibility with the store's network fingerprint.
- No CLI or end-user download orchestration yet. Preserve G4a/G4b/G4c functions and existing `operational_nwm.py` API unchanged.
- Query benchmark should later measure open+query latency, sparse reaches, 1k/10k batches, and snapshot stream, with cold/warm states described honestly.
- Safety: no network/downloads, no writes, no overwrite, no Git changes by query use. G5 changes are restricted to the new reader, tests and note.

## Usage

```python
from streamflow_getter.nwm_bulk_query import open_verified_nwm_store

store = open_verified_nwm_store(
    "/Users/gonzalo/streamflow_getter_workspace/data/nwm_bulk/stores/"
    "g4c-validation/conus/short_range/2026-04-19/t00z/zarr-zstd-16384",
    verify_full_matrix=True,
)

# User-requested reach order; native int32 or CF-decoded m3/s:
raw = store.get_reaches([181, 101, 179], lead_hours=[1, 2], raw=True)
flow = store.get_window([101], "2026-04-19T01:00:00Z", "2026-04-19T04:00:00Z")

for chunk in store.get_snapshot("2026-04-19T03:00:00Z", block_rows=16384, raw=True):
    # Operate on chunk.feature_ids and chunk.values; avoid national Python dicts.
    pass
```

**Mac validation:** `uv run --locked --extra operational pytest -q tests/test_nwm_bulk_g5_queries.py`, then run the G5 live-read smoke test in the conversation. A real Zarr integration test is included; if the optional Zarr dependency is missing, the test will skip rather than claim a real pass.

**G5 Mac validation (2026-12-02):** 163 targeted tests passed. Full-matrix checksum, reach selection, UTC windows and national snapshot validated against the real G4c Zarr store.
