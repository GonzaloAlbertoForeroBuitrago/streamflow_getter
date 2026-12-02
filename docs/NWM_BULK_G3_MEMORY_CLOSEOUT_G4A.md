# G3 memory attribution and G4a entry

**State: measured; G4a implementation is a narrow candidate, not a complete production bulk API.**

## Evidence from the Mac (December 2, 2026)

Three fresh-process repeats per method, 18 native leads, identical missing/zero counts and raw SHA-256 per lead:

| Phase | Median peak process RSS (MiB) |
|---|---:|
| Audit alone | 857.8 |
| HDF5 scan alone, parallel stripes | 263.4 |
| HDF5 scan alone, sequential vectors | 264.4 |
| Audit + parallel scan | 1,064.1 |
| Audit + sequential scan | 1,031.1 |

**D13:** The xarray/source-contract audit dominates observed memory in this setup. That is not proof of a leak or of the precise allocation responsible. `gc.collect()` did not lower observed live RSS after auditing, which may reflect allocator behavior, caching or retained references. Preserve all identity, source-version, time, and encoding checks. Optimize the audit separately and verify its exact behavior against the original implementation; do not publish scan-only stores.

The current G3 primary *candidate* for one CONUS short-range cycle is Zarr 3 with Blosc Zstd and `(16384, 18)` chunks, based on a 32.44 MiB verified local store, 174 objects, and median 32.5 ms national snapshot in the six-repeat fixed-store benchmark. This is not yet a cross-platform default or validated for long periods or other NWM versions.

## G4a boundary

This increment introduces a **single-lead source planner/stager** in `src/streamflow_getter/nwm_bulk.py`. It reuses `ForecastConfig`, `resolve_operational_source`, `resolve_operational_nwm_version`, and `inspect_native_channel_dataset`. It does **not** change reach-selective NWM readers, install a CLI, write Zarr data, stage all leads, or claim restart/recovery completeness.

The stager writes an HTTP 200 response in bounded blocks to a same-directory temporary file, requires GCS generation and Content-Length, optionally checks an authoritative expected SHA-256, validates NWM native/UTC/encoding metadata, and publishes without clobbering an existing destination. A separate JSON receipt records source generation, ETag, SHA-256, and contract metadata. Local reuse checks manifest/file bytes, but does **not** revalidate current remote freshness.

**Known G4a limitation:** A crash between atomic data publication and the separately published manifest leaves an unmanifested local file; the stager refuses to silently treat it as complete. The G4b manifest/recovery design should resolve it explicitly and handle concurrent workers and directory durability before claiming resumability. Remote generation being returned by GET provides provenance; it does not establish that the remote object remains unchanged afterward.

**Next after G4a tests:** review and rerun 201+ existing and new offline tests, smoke with existing dated f001 and optional known hash outside Git, then implement multi-lead manifests and bounded store construction only after source-layer validation. The high RSS of the 18-lead legacy audit remains a separate optimization gate.
