# Portable Quickstart and RouteLink network inputs

**Start with Section A of the single official notebook:**
[`streamflow_getter_package_demo.ipynb`](../examples/streamflow_getter_package_demo.ipynb).
The two modes use the same package and one `uv` environment:

- **A1–A2:** clone, install the declared extras, select the Jupyter kernel,
  run `quickstart.check_environment()` — **no spatial files or large downloads**.
  The optional `python -m streamflow_getter.quickstart sample` queries a real
  GEOGLOWS series over UTC but still does not need local Hydrofabric files.
- **A3–A5:** acquire version-matched RouteLink, Hydrofabric and regional
  GEOGLOWS data, then create the workspace-relative JSON with
  `python -m streamflow_getter.study_setup init --relative-paths`. Follow
  B0–B3 and C1–C3 to reproduce the full study.

## Geographic coverage

The Texas station is the default example. NWM inputs and the current study
backend cover CONUS (the contiguous United States). The remote GEOGLOWS reach
lookup and discharge do not depend on the local VPU 715 file. C1/C2 can run
without a regional GeoPackage; C3 uses that file for neighboring reaches.

`GEOGLOWS_VPU=None` makes C3 use the selected river's official `vpu` metadata.
For another station, A4 can be deferred until C3 reports its required region
and prints preparation commands. Existing regional files are reused. Missing
VPU metadata is reported rather than guessed, and a conflicting manual override
is rejected. Alaska, Hawaii and territories are not complete three-source
study targets in the current CONUS implementation.

## RouteLink provenance and versions

Choose the original **CONUS** files from the documented publication pages:

- [NWM 3.0.17 RouteLinks](https://www.hydroshare.org/resource/1fe9975004ce4b5097d41939afa14f84/)
- [NWM 3.1.6 RouteLinks](https://www.hydroshare.org/resource/7829f98541134532b1b35f19d3d883bf/)

Those are publication pages, not guaranteed direct-download URLs. For the
Texas historical example, a **3.0 source** is required in addition to the
3.1 source that may be prepared by `troute-lab`. The package's
`routelink_resources manifest` command accepts a verified local pair stored
beside its output JSON. It reuses the existing resolver, records SHA-256 and
relative paths, and refuses to overwrite the manifest. The CLI's `check`
command revalidates them.

The newer `study_setup init --relative-paths` flag stores config values such
as `../troute-lab/...` and `../data/geoglows` relative to
`config/study.json`. It is opt-in: **existing users and their absolute-path
configurations are unaffected**. The source manifest's file paths are also
relative to the manifest's own folder.

A declared source version, identical ID, nearest geometry or similar drainage
area **does not prove hydrologic equivalence or Hydrofabric compatibility**.
Missing values are not replaced with zero. UTC intervals and units are
preserved by the scientific backend. External network files, API keys and
output data must not be committed to Git.
