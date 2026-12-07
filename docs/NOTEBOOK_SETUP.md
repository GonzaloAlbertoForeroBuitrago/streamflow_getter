# Streamflow Getter notebook setup

Use [`examples/streamflow_getter_package_demo.ipynb`](../examples/streamflow_getter_package_demo.ipynb)
for the complete instructions and examples. It uses the package APIs introduced
through commit `50cc199` on the fork's `feature/nwm-retrospective-bulk` branch, or
a compatible later revision. Install from that checkout with the locked
dependencies.

## Choose a workflow

After environment setup in A1, run the A2 package check. Then follow the sections
for the work you want to do:

| Goal | Notebook sections | Required local data |
|---|---|---|
| Inspect and plot one reach from the retrospective | F1–F4 | Published national retrospective Zarr |
| Read across the retrospective/operational boundary | G1–G3 | Published retrospective and the no-DA pilot segment |
| Retrieve a station study and explore maps | A3–A5, B0–B3, C1–C3 | RouteLink, Hydrofabric; regional GEOGLOWS geometry for C3 |
| Check access, mapping, caching and exports | D1–D6 after B3 | The retrieved station study; D1/D3 make additional remote requests |

F and G have their own configuration cells and can run independently of the map
sections. They do not require RouteLink, Hydrofabric or `config/study.json`.
Run the selected section in order instead of running every notebook cell.

## 1. Use one checkout and its Python environment

The **checkout** contains the package code; its `.venv` contains Python and the
dependencies; the notebook's **kernel** runs that Python. Updating the code does
not require a new kernel when the existing kernel already uses this environment.
Restart the kernel after updating the package, then rerun the relevant setup
cells so Python loads the new modules.

### Existing checkout

Open a terminal in the repository you already use, wherever it is located. The
checkout may be outside the data workspace. Inspect its branch and revision,
then install the locked environment:

```bash
export SG_REPO="$PWD"
export SG_WORK="${SG_WORK:-$HOME/streamflow_getter_workspace}"
(
set -e
git status --short --branch
git log -1 --oneline
uv sync --locked --extra operational --extra spatial --extra parquet --extra notebook
)
```

This block does not switch branches or update Git history. Use a checkout that
contains `50cc199` and the updated notebook. Section A1 explains the selected
checkout before the optional external-data setup.

### First installation

For a new workspace, clone the same branch into the default location:

```bash
(
set -e
export SG_WORK="${SG_WORK:-$HOME/streamflow_getter_workspace}"
mkdir -p "$SG_WORK"
git clone --branch feature/nwm-retrospective-bulk --single-branch \
  https://github.com/GonzaloAlbertoForeroBuitrago/streamflow_getter.git \
  "$SG_WORK/streamflow_getter"
cd "$SG_WORK/streamflow_getter"
uv sync --locked --extra operational --extra spatial --extra parquet --extra notebook
)
```

If that checkout already exists, use the existing-checkout instructions. For a
custom data location, export `SG_WORK` in the terminal used to launch VS Code or
Jupyter, or set the workspace path in the notebook's configuration cell.

### Select the kernel

In VS Code, select the repository's `.venv` interpreter or its existing
**Python (Streamflow Getter package)** kernel. If the named kernel has not been
registered, run this once from that repository:

```bash
uv run --locked --extra operational --extra spatial --extra parquet --extra notebook \
  python -m ipykernel install --user \
  --name streamflow-getter-package --display-name 'Python (Streamflow Getter package)'
```

The notebook reports the running Python and imported package paths so you can
check which installation it uses. Plotly is included in the `notebook` extra and
provides the F/G plots; no separate Matplotlib installation cell is needed.

## 2. Keep code and local data organized

`SG_REPO` identifies the checkout. `SG_WORK` identifies the data workspace and
defaults to `~/streamflow_getter_workspace`. A3–A5 honor `SG_REPO`; when it is
unset, they use `$SG_WORK/streamflow_getter`. For a checkout in another location,
export `SG_REPO` in the same terminal before those blocks:

```bash
export SG_REPO="$PWD"
export SG_WORK="${SG_WORK:-$HOME/streamflow_getter_workspace}"
```

| Location | Contents |
|---|---|
| `$SG_REPO` | Git checkout, package code, examples and `.venv` |
| `$SG_WORK/config/study.json` | Map-study configuration with workspace-relative paths |
| `$SG_WORK/troute-lab` | Companion repository and original NWM spatial files |
| `$SG_WORK/data/geoglows` | Selected VPU GeoPackage and derived topology index |
| `$SG_WORK/data/nwm_retrospective/global` | Published national retrospective Zarr |
| `$SG_WORK/data/nwm_retrospective/no_da_continuation/segments` | Published operational no-DA segments |
| `$SG_WORK/results` | Saved station studies and caches |

External datasets, local configuration and results remain outside Git. Moving
the complete data workspace preserves the relative paths in `study.json`.
B0 loads that configuration explicitly; set `SG_STUDY_CONFIG` to select a
different configuration file. The notebook does not fall back to an older
guide-install configuration.

## 3. Read local national streamflow

F opens the completed archive
`data/nwm_retrospective/global/nwm_v3_0_retrospective_streamflow_CONUS.zarr`.
Its hourly streamflow covers **1979-02-01 01:00 UTC through
2023-02-01 00:00 UTC** for the 2,776,734-reach CONUS reference network. F inspects
the coordinates and variables, selects a reach and time interval, and plots only
that selection. Query intervals use an inclusive start and an exclusive end.

The optional full-archive acquisition example uses the package API.
`DOWNLOAD_RETROSPECTIVE=False` leaves acquisition disabled. To acquire or resume
an archive, review the resource settings and enable that example explicitly.
Local inspection, selection and plotting do not download additional data.

G uses the published pilot segment at:

```text
data/nwm_retrospective/no_da_continuation/segments/nwm_no_da_20230201T010000Z_20230202T010000Z.zarr
```

That segment contains **24 hours**, from 2023-02-01 01:00 UTC through
2023-02-02 00:00 UTC, from `analysis_assim_no_da` with one `channel_rt.tm00` source
per nominal hourly cycle. It extends the available local history by one day;
it is not a complete acquisition from 2023 to the present.

G defaults to `CHECK_NO_DA_SOURCES=False` and `DOWNLOAD_NO_DA=False`. Enable the
first option for the remote source preflight and the second to acquire or reuse
the supported pilot. The historical query itself reads local files and retains
product, literal model version, scheduled version and reference time per hour.

The retrospective uses nominal `(672, 30000)` chunks: 28 days by 30,000 reaches.
The pilot retains that nominal chunk shape but has only 24 logical hours. Its
timestamps and IDs, rather than its file positions alone, determine how the
query joins it to the retrospective. Common organization supports a continuous
query; it does not make the two model products scientifically identical.

For the storage and acquisition contracts, see
[`NWM_RETROSPECTIVE_R4_FULL_ARCHIVE.md`](NWM_RETROSPECTIVE_R4_FULL_ARCHIVE.md),
[`NWM_RETROSPECTIVE_NO_DA_BOUNDARIES.md`](NWM_RETROSPECTIVE_NO_DA_BOUNDARIES.md)
and [`NWM_RETROSPECTIVE_NO_DA_BRIDGE.md`](NWM_RETROSPECTIVE_NO_DA_BRIDGE.md).

## 4. Prepare station studies and maps

Follow A3 for versioned RouteLink sources and the national CONUS NWM v3
Hydrofabric. Use A5 to create the workspace-relative configuration with
`study_setup init --relative-paths`. A5 reuses and checks an existing configuration
instead of overwriting it. Run B0–B3, then C1/C2. These steps retrieve remote USGS,
NWM and GEOGLOWS data when requested.

The example uses USGS `08165500`, July 4, 2025 UTC and NWM 3.0. Register the actual
version-matched RouteLink source described in A3. A source manifest records
paths and hashes; it does not independently prove publisher identity or
hydrologic equivalence. An exploratory cross-version association remains
labeled as such.

A4 optionally prepares GEOGLOWS VPU 715 for the default station. For another
station, skip A4 initially and use the region reported by C3 after retrieval.
Keep `GEOGLOWS_VPU=None` to follow the selected river's official `vpu` attribute.
C3 reuses that regional GeoPackage or prints the commands to prepare it; C1/C2
remain available. VPU codes identify hydrologic regions, not states or river-ID
prefixes, and a contradictory explicit override is rejected.

The regional fetch command supports `--progress`, publishes verified data with
provenance, and does not overwrite existing files. The topology Parquet is
derived locally from the selected GeoPackage.

The current NWM examples cover CONUS. Alaska, Hawaii and territories require
their own network/product integration. Preserve exact IDs, UTC timestamps,
missing values and version evidence; geographic proximity and drainage-area
similarity do not establish equivalent hydrologic outlets.

For package validation, see [`QUALITY_GATES.md`](QUALITY_GATES.md).
