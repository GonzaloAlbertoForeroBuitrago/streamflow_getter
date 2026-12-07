# Retrospective continuation: verified boundary review

This increment prepares the boundary between the completed NWM 3.0 CONUS
retrospective and a future hourly `analysis_assim_no_da` continuation. It adds
offline planning, local source inspection, and explicit feature-ID projection.
It does **not** download the continuation, publish a new Zarr, modify the
retrospective, or implement the unified historical reader yet.

## Reuse of existing operational behavior

The continuation uses `ForecastConfig`, `resolve_operational_source(config, 0)`,
`resolve_operational_nwm_version(config)`, and
`ForecastConfig.validate_analysis_timestamps`. Raw source inspection reuses
`inspect_native_channel_dataset`.

The existing forecast staging, cycle validation, version registry, and completed
retrospective validators retain their behavior. `tm00` remains an analysis
selection, not a positive forecast lead.

## Time and chunk boundaries

The source retrospective contains 385,704 hourly records, starting at
`1979-02-01T01:00:00Z`. The nominal chunk shape is `(672, 30000)` in
`(time, feature_id)` order. The final retrospective block contains 648 logical
hours:

```text
385704 = 573 * 672 + 648
```

All planning intervals are UTC half-open intervals `[start, end_exclusive)`.

| Segment | Start UTC | Exclusive end UTC | Logical hours |
|---|---|---|---:|
| Existing retrospective final block | 2023-01-05 01:00 | 2023-02-01 01:00 | 648 |
| Initial operational continuation | 2023-02-01 01:00 | 2023-02-02 01:00 | 24 |
| Next complete aligned block | 2023-02-02 01:00 | 2023-03-02 01:00 | 672 |

The first continuation segment occupies the remaining **logical** 24 hours of
global temporal block 573. It must have its own operational manifest and store.
It must not replace retrospective block 573, its receipt, or any existing chunk.
The retrospective's 648 hours and the continuation's 24 hours remain physically
separate. A future collection reader will join them by valid time.

Normal national blocks contain 93 flow chunks. The final spatial chunk has
16,734 logical reaches. Edge padding is not an additional reach or a valid hour.
Requested endpoints and version-calendar boundaries may also create partial
segments. Calendar months are not used as substitutes for 672-hour blocks.

## Findings from three real no-DA files

The source files were fetched from the operational resolver's GCS bucket with
their object generations fixed. Three payloads total **26,060,324 bytes**.
The [evidence JSON](evidence/nwm_no_da_boundary_audit.json) records source URLs,
generations, response headers, SHA256 hashes, the index projections, and the
initial 24-hour inventory. These samples establish concrete compatibility;
they are not a completeness audit of the entire operational era.

| Nominal cycle / valid time | Registry expectation | Literal source label | Source feature count |
|---|---|---|---:|
| 2023-02-01 01:00 UTC | 2.1 | `v2.2` | 2,776,738 |
| 2023-09-20 12:00 UTC | 3.0 | `v3.0` | 2,776,734 |
| 2026-08-18 12:00 UTC | 3.1 | `v3.1` | 2,776,734 |

### Feature identity

The retrospective ordered feature-ID fingerprint is:

```text
ef516914c81d657c55a49e238a122e98c5dc02883533fc3ab65278718561890c
```

The v3.0 and v3.1 sample arrays match it exactly. The February 2023 sample has
every reference feature ID, plus `4800002`, `4800004`, `4800006`, and `4800007`.
Their source positions are 498970 through 498973, zero-based. An explicit
projection to the retrospective axis preserves all 2,776,734 reference reaches.
The mapping must record the four excluded source IDs. The original source and
its hash remain the provenance for this projection.

This is an index correspondence, not evidence that hydrofabric properties or
model physics stayed identical. No interpolation, spatial substitution, or
silent inner join is performed. This increment rejects projection when any
reference reach is absent.

### Version provenance

The literal `v2.2` label is present in the February file, together with
`code_version="v5.2.0-beta2"`. The calendar registry reports `2.1`. The audit
preserves both; it does not define an alias or rewrite the source label. A
calendar expectation alone is not proof of a file's declared version.

### Time provenance

In all three samples, `time` equals the nominal filename cycle, while
`reference_time` is three hours earlier. For the first continuation hour:

```text
nominal cycle / valid time: 2023-02-01T01:00:00Z
source reference time:     2023-01-31T22:00:00Z
```

The existing analysis timestamp validator already permits this. The resolver's
configuration uses the **nominal cycle**, not the physical reference coordinate,
to obtain its calendar expectation. Both times remain in the audit record.

### Product identity

All three sources declare `model_configuration="analysis_and_assimilation"` and
`model_output_type="channel_rt"`. That generic configuration attribute does not
distinguish DA from no-DA. Product identity must also bind the exact no-DA object
key and generation obtained from the operational resolver.

A local file accompanied by a caller-supplied URL/generation is reported as a
**supplied identity**, not proof of an HTTP acquisition. A production downloader
must bind the received bytes to the requested remote generation.

### Encoding

The three raw files share `int32` flow values, units `m3 s-1`, fill/missing value
`-999900`, float32 scale bits `0ad7233c`, and float32 offset bits `00000000`.
The exact scale is `0.009999999776482582`. They can be projected without
converting the national flow matrix to floating point. Valid zeros remain zero;
the fill value remains distinct.

The operative source uses NetCDF deflate compression. A future writer must build
the agreed Zarr chunks and compress them; the operational payload is not already
organized as the retrospective's Zarr objects.

## Initial 24-hour source inventory

The metadata-only inventory found **24 of 24** requested `tm00` objects from
`2023-02-01T01:00:00Z` through `2023-02-02T00:00:00Z`, inclusive. Their source
payload sizes total **236,140,274 bytes** (approximately 225.20 MiB).

The inventory did not download those 24 payloads. Presence and size do not prove
that all files satisfy the scientific contract; each file must be inspected
during acquisition. Only the three source payloads listed above were inspected
in this review.

## Read-only use

Plan the first 24-hour segment without network access or data writes:

```bash
uv run --locked --extra operational \
  python examples/nwm_retrospective_no_da_boundaries.py
```

Inspect an existing complete retrospective as well:

```bash
uv run --locked --extra operational \
  python examples/nwm_retrospective_no_da_boundaries.py \
  --retrospective-store /absolute/path/to/nwm_v3_0_retrospective_streamflow_CONUS.zarr
```

The second command checks the completion metadata and the feature/time
coordinates. It does not read `streamflow`, rescan all flow hashes, or revalidate
every source object. It does not change any manifest.

To inspect a previously acquired no-DA NetCDF, also supply `--source-file` and
its `--source-cycle-utc`. `--source-url`, `--source-generation`, and
`--expected-sha256` are optional supplied provenance/integrity information. This
example never fetches a missing file.

## Validation and next implementation boundary

Offline tests cover exact seam alignment, partial chunks, leap days, nominal
version boundaries, hourly UTC validation, source resolution, reference-time
preservation, version-label disagreement, reordered/extra/missing IDs, and
integer/zero/fill preservation.

The next increment can acquire the 24-hour bridge with generation-bound
receipts, build its native-integer Zarr, and introduce the common historical
reader. It must retain the new provenance distinctions and the original
retrospective completion contract.

### Recorded validation

Validation ran in an isolated checkout based on commit
`8b09cd961af8fca39a993321e40019b4c8c312dd`, using the existing `uv.lock`.
The user's Mac data directory was not accessed.

- New boundary, audit, and local-example tests: **106 passed**.
- Full tests and benchmark-test regression with operational, spatial, parquet,
  and notebook extras: **1,933 passed**.
- Ruff 0.17.6 checks pass for the added Python files and the updated package
  exports.
- The local example was tested with a genuinely published small Zarr. Invalid
  flow chunk bytes deliberately make any accidental flow read fail; the
  coordinate-only inspection succeeds and does not modify files.
- The audit and exact-ID projection were exercised against all three real
  sample NetCDF files. The projected raw integers, valid zeros, and missing
  values are preserved.
