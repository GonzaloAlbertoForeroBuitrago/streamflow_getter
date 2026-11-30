# Streamflow Getter — portable quickstart and versioned RouteLink inputs

This guide supplements [`NOTEBOOK_SETUP.md`](NOTEBOOK_SETUP.md). Its goal is one
maintained public notebook, with scientific logic in the package rather than
notebook-specific scripts. The project is currently a development checkout;
**do not assume a PyPI release or that upstream/main contains this branch**.

## Two levels of use

**Fast smoke check — no spatial downloads.** From your own clone of the
published feature branch (in any directory), install the declared extras and
register the kernel:

```bash
uv sync --locked --extra operational --extra spatial --extra parquet --extra notebook
uv run --locked --extra notebook python -m ipykernel install --user \
  --name streamflow-getter-package --display-name 'Python (Streamflow Getter package)'
uv run --locked --extra operational --extra spatial --extra parquet --extra notebook \
  python -m streamflow_getter.quickstart check
```

Open `examples/streamflow_getter_package_demo.ipynb`, select the kernel above,
and run the **A6 quickstart cell**. This checks Python imports and installed
extras without accessing the internet or local hydrologic resources. For an
**optional live** source check without the large mapping files:

```bash
uv run --locked --extra operational --extra spatial --extra parquet --extra notebook \
  python -m streamflow_getter.quickstart sample
```

The live example queries actual GEOGLOWS V2 `river_id=770578531` over
`2025-07-04T03:00:00Z`–`12:00:00Z` (UTC, half-open interval). Its values are
*not* bundled or simulated. Remote service failures are reported, not replaced
by zeros. A successful check does **not** validate river-network equivalence.

**Full map mode — external resources required.** B0–B3 → C1–C3 in the same
notebook additionally require NWM RouteLink, the network-compatible NWM
Hydrofabric, the corresponding GEOGLOWS VPU GeoPackage and its locally derived
Parquet topology index. These can be multiple GB. Use
[`NOTEBOOK_SETUP.md`](NOTEBOOK_SETUP.md) for approved sources and disk-space
warnings. No data download occurs simply from importing the package.

## Prepare a portable, versioned RouteLink manifest (no national inventory)

The historical 8,616-station research audit is **not** a prerequisite for other
users. The scientific `VersionedRouteLinkResolver` already reads native
RouteLink `.tar`, `.tar.gz`, `.csv`, or `.nc` sources, rejects explicit version
mismatches and pins exact SHA-256 checksums. This setup only registers two
user-obtained, release-specific files and stores **relative paths**.

The documented source pages are:

- [NWM 3.0.17 RouteLinks](https://www.hydroshare.org/resource/1fe9975004ce4b5097d41939afa14f84/)
- [NWM 3.1.6 RouteLinks](https://www.hydroshare.org/resource/7829f98541134532b1b35f19d3d883bf/)

These publication pages provide version attribution; they are not direct
file-download URLs. Follow each publication's download/license procedure and
choose its original **CONUS** archive/CSV. Filename, release, and geographic
domain must be checked before use. Alternatively, use official version-matched
NetCDF RouteLink files produced by the existing `troute-lab` setup, taking care
not to substitute 3.1 for 3.0. **We have not yet verified that downloading a
file from those pages reproduces the hashes of the developer's historical
research inputs.** Do not label them interchangeable until checked.

Save the two files in *one user-owned data directory*, e.g.:

```bash
DATA="$HOME/.local/share/streamflow_getter/network"
mkdir -p "$DATA"
# Download through the publication pages into DATA, and name files
# RouteLinks_NWM_3.0.17.tar.gz and RouteLinks_NWM_3.1.6.tar.gz.
# Do not rename a file unless you have verified its contents/version.

uv run --locked --extra operational --extra spatial --extra parquet --extra notebook \
  python -m streamflow_getter.routelink_resources sources

uv run --locked --extra operational --extra spatial --extra parquet --extra notebook \
  python -m streamflow_getter.routelink_resources manifest \
  --route30 "$DATA/RouteLinks_NWM_3.0.17.tar.gz" \
  --route31 "$DATA/RouteLinks_NWM_3.1.6.tar.gz" \
  --out "$DATA/routelink_sources.json"

uv run --locked --extra operational --extra spatial --extra parquet --extra notebook \
  python -m streamflow_getter.routelink_resources check \
  --manifest "$DATA/routelink_sources.json"
```

The command validates both files by reusing the existing resolver, records
checksums, counts, and embedded version evidence (if present), and refuses to
overwrite a manifest or register sources outside its directory. Moving the
whole directory together preserves its relative paths. It does **not** build
an inventory audit or claim hydrologic equivalence. For RouteLink archives
without an embedded version, provenance explicitly remains `declared_only`;
verify the corresponding original publisher and release manually.

For a **new** configuration created through the existing setup CLI, use the
portable manifest via the new, backwards-compatible alias:

```bash
uv run --locked --extra operational --extra spatial --extra parquet --extra notebook \
  python -m streamflow_getter.study_setup init \
  --config "$HOME/.config/streamflow_getter/study.json" \
  --routelink "$DATA/RouteLinks_NWM_3.1.6.tar.gz" \
  --routelink-sources-manifest "$DATA/routelink_sources.json" \
  --hydrofabric "$HOME/Documents/troute-lab/data/NWM_v3_hydrofabric.gdb" \
  --workspace "$HOME/.local/share/streamflow_getter/workspace" \
  --geoglows-dir "$HOME/.local/share/streamflow_getter/geoglows"
```

The existing JSON key `routelink_audit_manifest` remains supported **for
backward compatibility**, accepting either the original inventory-audit schema
or this new, clearly labeled source-registration schema. This does not change
any previously saved results. The existing legacy audit manifest on the
developer's machine remains valid. New users should run the source `check`
command before starting the full notebook.

## Reproducibility and quality gates

Run from the repository clone:

```bash
uv lock --check
uvx ruff check src tests examples/streamflow_getter_package_demo.ipynb
uvx ruff format --check src tests examples/streamflow_getter_package_demo.ipynb
uv run --locked --extra operational --extra spatial --extra parquet --extra notebook \
  python -m pytest -q --ignore=examples
uv build
```

Before publishing, perform an isolated wheel install and run `quickstart check`
outside the checkout. For the full maps, separately validate real NOAA/USGS/
GEOGLOWS retrievals, source provenance, version compatibility, area units,
UTC interval semantics, missingness and the actual user-facing widgets.

The package does not include the source data, secret API keys, large archives
or local Parquet outputs. Keep those out of Git. Hydrofabric geometry
compatibility is independent of choosing a version-matched RouteLink;
scientific limitations must remain visible. No commit or push is performed
by the integration tool.
