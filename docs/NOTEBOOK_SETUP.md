# Streamflow Getter — one-workspace installation

The **official step-by-step instructions are in Section A** of
[`examples/streamflow_getter_package_demo.ipynb`](../examples/streamflow_getter_package_demo.ipynb).
Do not install a similarly named PyPI package: this is a development-branch example.

## Workflow

1. Create `$HOME/streamflow_getter_workspace/` and clone the public
   `feature/backend-package-api` branch into its `streamflow_getter/` subdirectory.
2. Run `uv sync --locked` with `notebook`, `operational`, `spatial` and `parquet`
   extras. Register `streamflow-getter-package` and select it in VS Code.
3. Run the notebook's **A2 Quickstart** (no large datasets or remote data).
4. Follow A3 for RouteLink 3.0/3.1 and the national CONUS NWM v3 Hydrofabric.
   A4 optionally prepares GEOGLOWS VPU 715 for the default example. For another
   station, skip A4 initially and prepare the region reported by C3 after B3.
5. Generate `config/study.json` with the package's **`study_setup init --relative-paths`**
   command (A5). B0 finds it automatically next to the checkout. Use B0–B3,
   then maps C1–C3. D1–D6 are optional scientific diagnostics.

## Workspace layout

```text
streamflow_getter_workspace/
  streamflow_getter/      # Git clone; uv creates .venv here
  troute-lab/             # Companion repository and original NWM spatial files
  data/geoglows/         # Downloaded VPU GeoPackage + derived index
  config/study.json      # Workspace-relative paths; user-owned, not committed
  results/               # Model outputs and cache; not committed
```

**Data provenance.** Full-map data are not packaged in the Python wheel. The
troute-lab downloader is reused for NWM inputs; the package's
`routelink_resources` CLI validates user-supplied exact-release RouteLinks and
writes a source manifest (without a national inventory). Its source registry
records SHA-256 but does not prove an external file's publisher or hydrologic
equivalence. `geoglows.resources` discovers/fetches one regional GeoPackage and
derives topology Parquet locally. Large downloads require explicit approval.

**Example:** USGS 08165500, July 4, 2025 UTC, NWM 3.0, GEOGLOWS VPU 715.
Texas is an example, not the retrieval boundary. B3 and C1/C2 reuse national
CONUS NWM inputs and remote GEOGLOWS services for other CONUS locations.
Keep `GEOGLOWS_VPU=None`: C3 follows the selected river's official ArcGIS
`vpu` attribute and reuses the corresponding local GeoPackage. If that file
is missing, C3 prints commands to prepare it; C1/C2 remain usable. VPU codes
identify hydrologic processing regions, not states or river-ID prefixes.
An explicit VPU override that contradicts the service metadata is rejected.
Alaska, Hawaii and territories require their own NWM network/product integration;
this notebook does not establish complete three-source coverage there.
Do not interchange reach IDs from different model releases without evidence.

The regional fetch command supports `--progress`. It streams into a temporary
file, validates source size and SHA-256, then publishes the data and provenance
without overwriting existing files. It does not download the worldwide Zarr.

The notebook uses `StudyConfiguration.load()` once and thereafter only the
resolved paths from the package; no hardcoded `/Users/...` paths. Moving the
*entire workspace together* preserves config paths. Users with an earlier
configuration can continue using the package's legacy config lookup.

For release quality, see [`QUALITY_GATES.md`](QUALITY_GATES.md). No PyPI
release or upstream-merge approval is claimed by this tutorial.
