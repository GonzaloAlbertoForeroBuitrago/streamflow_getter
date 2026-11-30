# Streamflow Getter — reproducible installation for the official notebook

**Audience:** students and researchers. **Supported demonstration:** USGS 08165500, 2025-07-04, NWM 3.0 and GEOGLOWS V2 VPU 715. **One official notebook:** `examples/streamflow_getter_package_demo.ipynb`.

The notebook and its map components use the same Python backend. External model datasets are not distributed in the wheel or stored in Git. Clone the actual branch containing this version of the source code; the public upstream `main` may not yet include these experimental modules. **There is no implied PyPI release.** Do not install an unverified similarly named package.

## 1 — Install Python and the declared extras

On macOS/Linux (or Ubuntu under WSL2), install Git, VS Code with Python/Jupyter extensions, and [uv](https://docs.astral.sh/uv/getting-started/installation/). Then from your own clone of the `feature/backend-package-api` development branch:

```bash
cd streamflow_getter || exit 1
uv sync --locked --extra operational --extra spatial --extra parquet --extra notebook
uv run --locked --extra notebook python -m ipykernel install --user \
  --name streamflow-getter-package \
  --display-name 'Python (Streamflow Getter package)'
```

Use the kernel registered above. Keep `pyproject.toml` and `uv.lock` in sync when modifying extras. On a fresh computer, check that the **notebook extra** includes `ipykernel`, `ipywidgets`, `ipyleaflet`, `plotly`, and `nbformat`; the **spatial extra** includes `geopandas`, `pyogrio`, `shapely`, and coordinate-reference libraries; the **parquet extra** includes `pyarrow`; and remote access includes `s3fs`, `xarray` and `zarr`. Confirm these from the *actual branch* of `pyproject.toml`, not from the packages installed on the developer's machine.

## 2 — Obtain NWM RouteLink and Hydrofabric (external inputs)

Reuse [James Halgren's troute-lab](https://github.com/jameshalgren/troute-lab) procedures instead of copying their downloader into a second package:

```bash
mkdir -p "$HOME/Documents"
cd "$HOME/Documents" || exit 1
git clone https://github.com/jameshalgren/troute-lab.git
cd troute-lab/repro/network_stats || exit 1
REQUIRED_ONLY=1 uv run python fetch_data.py
cd ../.. || exit 1
uv run python - <<'PY'
import sys
sys.path.insert(0, 'explorer/scripts')
from fetch_inputs import hydrofabric
assert hydrofabric(check=False), 'Hydrofabric failed download or source validation'
PY
```

Expected local paths from that workflow:

- `$HOME/Documents/troute-lab/repro/network_stats/data/RouteLink_CONUS.nc`
- `$HOME/Documents/troute-lab/data/NWM_v3_hydrofabric.gdb`

The Hydrofabric can require multiple gigabytes of disk space. See [troute-lab documentation](https://github.com/jameshalgren/troute-lab/blob/main/explorer/README.md) for the actual source URL and checksums. **The RouteLink produced by this workflow may be NWM network 3.1, not the release for the historical NWM 3.0 example.** For a release-matched station-to-reach study, use a compatible RouteLink and the package's audited manifest. An external source for NWM **3.0.17** RouteLinks is recorded at [CUAHSI HydroShare](https://hydroshare.cuahsi.org/resource/1fe9975004ce4b5097d41939afa14f84/). Its download format must be reconciled with the package's current RouteLink resolver; a raw resource file is **not automatically** a verified audit manifest.

Until a compatible source is configured, the notebook's exploratory policy records the limitation rather than labeling the cross-release mapping verified. `CROSS_VERSION_POLICY="strict"` rejects such mismatches. Never change a feature ID just to make two hydrographs agree.

## 3 — Retrieve only the relevant GEOGLOWS river network

The [GEOGLOWS V2 data catalog](https://training.geoglows.org/rfs/datasets/catalog/) documents the public anonymous `s3://geoglows-v2/hydrography/` bucket. A stream GeoPackage contains the `LINKNO`, `DSLINKNO`, `DSContArea`, `USContArea`, geometry and other topology properties ([hydrography schema](https://training.geoglows.org/rfs/datasets/hydrography/)). The Texas example uses VPU **715**, but do not assume the same VPU for other regions.

First discover and inspect the exact, versioned source object. We deliberately do **not** guess the nested S3 directory:

```bash
cd streamflow_getter || exit 1
URI="$(uv run --locked --extra operational --extra spatial --extra parquet --extra notebook \
  python -m streamflow_getter.geoglows.resources discover --vpu 715)"
printf 'Public GEOGLOWS VPU 715 source: %s\n' "$URI"
```

Then explicitly authorize the VPU-only download (hundreds of MB; no AWS account required):

```bash
GEOGLOWS_DIR="$HOME/.local/share/streamflow_getter/geoglows"
uv run --locked --extra operational --extra spatial --extra parquet --extra notebook \
  python -m streamflow_getter.geoglows.resources fetch --vpu 715 \
  --source-uri "$URI" --directory "$GEOGLOWS_DIR"
uv run --locked --extra operational --extra spatial --extra parquet --extra notebook \
  python -m streamflow_getter.geoglows.resources index \
  --gpkg "$GEOGLOWS_DIR/streams_715.gpkg"
```

The Python downloader verifies that the number of bytes equals the S3 content length, records a local SHA-256 digest and source URI in a provenance sidecar, and **refuses overwrites**. If the provider supplies an independently verified SHA-256, add `--sha256 VALUE` for source-validated integrity. **A locally computed SHA-256 alone does not authenticate the provider's original file.** The index is generated once from GeoPackage attribute columns without reading full river geometries; it preserves the exact native `LINKNO`/`DSLINKNO` identities and `DSContArea` in m². No second remote metadata download is required. Existing valid topology indexes are reused without overwriting them.

**Do not download the full retrospective Zarr.** The `fetch_geoglows_retrospective()` adapter reads selected `river_id`s and UTC intervals directly from the public store. Remote HTTP/S3 failures are reported separately; missing discharge never becomes zero.

## 4 — Create a local JSON study configuration

New users can create an isolated user-local configuration. The command fails if the JSON already exists, protecting settings and credentials from accidental replacement:

```bash
cd streamflow_getter || exit 1
uv run --locked --extra operational --extra spatial --extra parquet --extra notebook \
  python -m streamflow_getter.study_setup init \
  --config "$HOME/.config/streamflow_getter/study.json" \
  --routelink "$HOME/Documents/troute-lab/repro/network_stats/data/RouteLink_CONUS.nc" \
  --hydrofabric "$HOME/Documents/troute-lab/data/NWM_v3_hydrofabric.gdb" \
  --workspace "$HOME/.local/share/streamflow_getter/workspace" \
  --geoglows-dir "$HOME/.local/share/streamflow_getter/geoglows"

uv run --locked --extra operational --extra spatial --extra parquet --extra notebook \
  python -m streamflow_getter.study_setup check --vpu 715
```

The existing `~/Documents/streamflow_getter_guide_install/streamflow_getter_config.json` is supported as a backwards-compatible fallback for prior researchers. For another JSON location, set `STREAMFLOW_GETTER_CONFIG` to that file **before launching Jupyter**, or pass the explicit `--config` flag to the CLI. To configure an audited multi-version RouteLink, add its local manifest path through `--routelink-audit-manifest` when creating a new config, or edit your own JSON securely; the package does not ship a locally generated audit for other machines.

## 5 — Run preflight, tests, and the only public example

```bash
cd streamflow_getter || exit 1
uv lock --check
uvx ruff check src tests examples/streamflow_getter_package_demo.ipynb
uvx ruff format --check src tests examples/streamflow_getter_package_demo.ipynb
uv run --locked --extra operational --extra spatial --extra parquet --extra notebook \
  python -m pytest -q --ignore=examples
uv build
code examples/streamflow_getter_package_demo.ipynb
```

Run **B0–B3 → C1/C2/C3 → D1–D6**. B0 checks core local inputs before requesting USGS/NWM/GEOGLOWS. C3 builds the derived regional topology as needed from the original GeoPackage. A missing optional VPU is reported; C1/C2 and the study remain unchanged. Do not put data, API keys, exported Parquet, or build caches into the Git commit.

## Known limits and quality gates

- A notebook from the development checkout is not proof that its wheel can be installed cleanly. Before PyPI or upstream merging, test `uv build`, install the **built wheel** in a fresh isolated environment, and run import/CLI/nbformat smoke checks there.
- The versioned RouteLink audit is an explicit local scientific resource; we have not supplied a national, automatically verified installer for that manifest. Release-matched mapping and Hydrofabric geometry compatibility are **distinct** checks.
- For regions other than Texas, obtain the correct VPU code. Do not infer hydrologic equivalence merely from nearest geometry or basin area.
- External data are provided by NOAA, USGS and GEOGLOWS and may be slow or unavailable. No network-dependent test belongs in the ordinary fast unit suite.
- Check copyright/licensing/attribution for third-party datasets and get the original repository maintainer's approval before publishing to PyPI. Release quality requires review of project metadata, versioning, license, optional extras, sdist contents and CI; this candidate does **not** assert those gates have already passed.
