# Streamflow Getter — quality and release gates

This candidate is a **source-level improvement**, not a PyPI release.

## Mandatory local validation

```bash
cd ~/Documents/streamflow_getter || exit 1
uv lock --check
uv sync --locked --extra operational --extra spatial --extra parquet --extra notebook
uvx ruff check src tests examples/streamflow_getter_package_demo.ipynb
uvx ruff format --check src tests examples/streamflow_getter_package_demo.ipynb
uv run --locked --extra operational --extra spatial --extra parquet --extra notebook \
  python -m pytest -q --ignore=examples
uv build
```

Before a commit, inspect the actual staged diff, its notebook outputs and imports, and the full dependency metadata. No `git add .`: explicitly stage only approved source, tests, docs, pyproject/uv.lock if changed, and **the one official notebook**.

## Clean-room acceptance on a second environment

1. Build the wheel and sdist on the intended release branch, and verify both package scientific modules and example module paths are included.
2. In a new venv away from the checkout, install the built wheel **with the intended optional extras**. A source checkout run alone does not establish wheel correctness.
3. Import the public API, `streamflow_getter.study_setup`, `streamflow_getter.geoglows.resources`, the optional GEOGLOWS neighbors widget and the data access adapters. Ensure optional modules emit useful errors only when their extras are needed.
4. Run `python -m streamflow_getter.study_setup --help` and its offline checks with a temporary fixture. Run `python -m streamflow_getter.geoglows.resources --help`, then offline unit tests.
5. Verify the notebook has **34 valid cells, no saved outputs/widget state, no personal paths or credentials**, one version of each map section, and references `examples/streamflow_getter_package_demo.ipynb` only.
6. On an authorized live machine, confirm RouteLink version compatibility, GEOGLOWS VPU resource acquisition and the C1/C2/C3 controls. Record all external dataset versions, SHA-256 provenance and any remaining Hydrofabric geometry uncertainty.
7. Confirm that `docs/ROADMAP.md` and the upstream repository maintainer permit the intended scope. Finish packaging metadata (licensing, authorship, URLs, semantic version, optional dependency extras), CI on supported Python versions, and manual release approval before `twine upload` / `uv publish`.

## Module responsibility boundaries

- `study_setup.py`: configuration discovery, safe creation, preflight only (no scientific retrieval).
- `geoglows/resources.py`: official VPU discovery/download and metadata/index preparation (no reach selection or plotting).
- `geoglows/topology.py`: graph adjacency, area definitions, network diagnostics.
- `geoglows/exploration.py`: closest and one-hop upstream/downstream analysis and series retrieval cache.
- `visualization/geoglows_neighbors.py`: optional ipyleaflet/Plotly presentation and UI callbacks.
- `station_comparison.py` / `multi_source_streamflow.py`: coordinate data providers, provenance, UTC alignment and selected identifiers.
- `study_report.py`: format report from real backend metadata.
- Official notebook: users' selection/configuration, invoking the public API, rendering maps and interpreting the diagnostic outputs — not scientific computation.

Avoid refactoring every existing function simply for shorter code; changes to valid-time semantics, model versioning, missingness, zero flows, and drainage-area definitions must have focused tests and clear scientific justifications.
