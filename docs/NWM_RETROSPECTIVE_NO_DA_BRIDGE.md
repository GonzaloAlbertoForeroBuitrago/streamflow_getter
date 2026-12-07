# Initial operational no-DA continuation of the NWM retrospective

This increment acquires **only the first 24 hourly outputs after the published
NWM 3.0 CONUS retrospective** and provides a local query across the boundary.
It is an integration pilot, not a downloader for every operational hour since
2023. Its prerequisite is the no-DA boundary planning/audit increment.

## Dataset identity and time interval

The existing archive ends at **2023-02-01 00:00 UTC**, inclusive. The pilot uses
`analysis_assim_no_da`, `channel_rt`, CONUS, and exactly one `tm00` object for
each nominal hourly cycle in:

```text
[2023-02-01T01:00:00Z, 2023-02-02T01:00:00Z)
```

There are 24 outputs, ending at 2023-02-02 00:00 UTC. A metadata inventory of
these objects identified **236,140,274 bytes (225.201 MiB)** of native source
payload. A new preflight checks the actual objects again and pins their GCS
generations before downloading. The default transfer limit is 512 MiB.

`ForecastConfig`, the existing operational source resolver and version registry,
`validate_analysis_timestamps`, and the native channel contract are reused.
The existing forecast validator remains separate: analysis is not treated as a
zero-hour short-range forecast.

The sampled February 2023 sources declare `v2.2`, while the operational calendar
registry returns `2.1`. Both fields are retained. `tm00` has a valid time equal
to the nominal requested cycle; its physical `reference_time` is read from the
file and may be earlier. The observed three-hour offset is not overwritten.

The source header's generic `analysis_and_assimilation` configuration cannot
distinguish assimilated and no-DA output. Source identity therefore comes from
the exact resolved no-DA URL and the HTTP response's pinned generation, together
with a local SHA256 receipt. The standalone offline audit remains explicitly
unbound to a remote transfer; the downloader adds a separate transport receipt.

## Immutable retrospective and independent continuation

The retrospective directory and its completion manifests remain unchanged.
Operational sources and the resulting segment live under a separate workspace:

```text
no_da_continuation/
    native/conus/analysis_assim_no_da/YYYY-MM-DD/tCCz/
    segments/nwm_no_da_20230201T010000Z_20230202T010000Z.zarr/
```

The date partition is necessary because NOAA's hourly filenames do not contain
the date. Native NetCDFs and their receipts remain available for verification
and retry; the workflow does not delete them automatically.

| Property | Continuation segment |
| --- | --- |
| Data variable | `streamflow` |
| Dimensions | `(time, feature_id)` |
| Logical shape | `(24, 2776734)` |
| Nominal Zarr chunks | `(672, 30000)` |
| Zarr format | Version 2, consolidated metadata |
| Native values | Packed little-endian `int32` |
| Missing sentinel | `-999900` |
| Scale | Original float32 value, `0.009999999776482582` |
| Offset | `0.0` |
| Units after decoding | `m3 s-1` |
| Compression | Plain Zstd, level 9 |
| Time encoding | Hours since `1979-02-01T01:00:00`, UTC |
| Source and version details | One provenance record per output hour |

The pilot occupies the remaining 24 hours of logical global block 573, starting
at offset 648. **Its own Zarr row 0 is 2023-02-01 01:00 UTC.** It does not contain
648 empty prefix rows and does not replace the retrospective's block 573.
The logical coordinates join the stores. Each stored physical chunk retains
the nominal 672-hour shape with padding beyond the segment's 24 logical rows.
Padding is outside the time dimension and is never returned as another hour.

Feature matching uses exact integer IDs. Every retrospective ID must exist in
each source. Extra source IDs are recorded, and values are projected onto the
canonical retrospective coordinate order. The four additional IDs observed in
February 2023 are `4800002`, `4800004`, `4800006`, and `4800007`; this list is
discovered per source rather than used as a hard-coded deletion rule. Matching
IDs does not establish that model physics, forcings or reach geometries stayed
unchanged between versions.

## Memory, disk, integrity and interruption

Sources are downloaded sequentially in this pilot. The shared native transport
streams bounded byte buffers, validates the response URL, generation, ETag and
size, audits the NetCDF, and publishes data and a SHA256 receipt without
overwriting existing files. An existing complete receipt is rechecked locally
before reuse. Missing sources are errors; another product is never substituted.

The writer reads one native hourly vector at a time and builds a temporary
disk-backed integer matrix of the 24 logical hours. It then compresses each
spatial chunk once. It never allocates a full 672-hour national matrix in RAM.
The temporary logical matrix is about 254 MiB; one nominal physical flow chunk
is about 77 MiB. Coordinate alignment and codec buffers add working memory.

Preflight reserves a deliberately conservative amount of disk: all native
sources, the temporary logical matrix, a compression upper bound for all padded
physical chunks, metadata, and the requested free-space reserve. This can be
several GiB more than the final compressed store. The displayed disk reservation
is **not** a predicted download size or final Zarr size.

The segment has an exclusive sibling lock, a private work directory, checked
metadata and coordinates, checksums for all stored objects, and per-hour source
provenance. Publication occurs only after validation. Normal exceptions clean
only the current writer's private work; completed native receipts remain.
A hard process termination may leave a lock or private work directory requiring
inspection. This increment does not implement automatic lock removal or orphan
recovery for continuation stores.

## Command-line example

The example accepts explicit paths and uses the installed package. From the
repository, the existing locked environment is sufficient:

```bash
uv run --locked --extra operational \
  python examples/nwm_retrospective_no_da_bridge.py \
  --retrospective-store /path/to/nwm_v3_0_retrospective_streamflow_CONUS.zarr \
  --workspace /path/to/no_da_continuation
```

This default operation reads local coordinates and sends metadata-only HEAD
requests. It writes no Zarr and downloads no streamflow payload. Add `--execute`
to acquire the fixed 24-hour pilot and run a small query across the boundary.
Use `--verify-local` to repeat full validation of the small continuation segment
and the boundary query without contacting NOAA.

The original retrospective does not need to be downloaded, copied or repacked.
The program has no Git commit, push or pull-request action.

## One local historical query

```python
from pathlib import Path

from streamflow_getter.nwm.retrospective_bulk import read_nwm_history

base = Path.home() / "streamflow_getter_workspace/data/nwm_retrospective"
retrospective = base / "global/nwm_v3_0_retrospective_streamflow_CONUS.zarr"
continuation = (
    base / "no_da_continuation/segments"
    / "nwm_no_da_20230201T010000Z_20230202T010000Z.zarr"
)

history = read_nwm_history(
    retrospective,
    [continuation],
    feature_ids=[101, 4289887],
    start="2023-01-31T23:00:00Z",
    end_exclusive="2023-02-02T01:00:00Z",
)

print(history)
print(history["streamflow"].to_pandas())
print(history["source_product"].values)
print(history["nwm_version_literal"].values)
```

The result is an eager, bounded `xarray.Dataset` with 26 times and two features:
two retrospective hours and 24 operational no-DA hours. Selection is by valid
UTC time. The end bound is exclusive. Requested feature order is preserved.
Decoded values are m3/s; valid zeros remain zero and the native missing sentinel
becomes NaN. `raw=True` returns packed integers with their CF decoding attributes.

The result includes time-indexed `source_kind`, `source_product`,
`nwm_version_literal`, `scheduled_operational_version` and `reference_time`.
Retrospective hours have no operational cycle reference (`NaT`). This metadata
keeps the transition visible for subsequent scientific use.

The reader performs no network requests and no writes. It validates publication,
metadata and coordinates, then hashes and decodes only the flow chunks needed
by the selection. A missing or corrupt selected object raises an error rather
than silently appearing as a legitimate missing streamflow value. It does not
rescan every flow object in the 327-GB archive. Missing hours, duplicate hours,
overlapping stores, unknown IDs and incompatible reference networks are errors.

The default result limit is one million values; callers can set `max_values`
explicitly. This bounds the returned array, not total chunk decompression work:
a long time series for one reach still touches one spatial chunk in each time
block. The reader is a small-query interface, not a national model-evaluation
engine. Opening the original Zarr directly still reads only the retrospective;
`read_nwm_history` is the function that combines the separate datasets.

## Validation scope

Automated tests cover pinned transfer, native receipt reuse, projection,
encoding, segment publication, resource budgets, corrupted or missing chunks,
and queries across a real synthetic Zarr boundary. Live evidence for the
24-hour pilot is recorded separately in `docs/evidence/nwm_no_da_bridge_pilot.json`.
The cloud pilot uses an independently retrieved coordinate vector whose ordered
SHA256 equals the retrospective reference; it does not have access to the user's
full local archive. The example's final boundary query is therefore also run on
the user's machine against the actual published retrospective.

A successful pilot establishes this boundary's acquisition and read path. It
does not establish complete operational availability, uninterrupted coverage or
unchanged scientific configuration from February 2023 to the present. A later
increment must add bounded multi-segment orchestration and coverage reporting
before attempting that larger acquisition.
