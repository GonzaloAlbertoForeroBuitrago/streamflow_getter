# Streamflow Getter — reproducibility and quality gates

1. `uv lock --check`, Ruff on changed package modules, the official notebook,
   and new tests (do not modify unrelated legacy tests merely to reformat).
2. `uv run --locked --extra operational --extra spatial --extra parquet --extra
   notebook python -m pytest -q --ignore=examples`.
3. `uv build --wheel`; install that wheel in an *independent* venv and run
   `python -m streamflow_getter.quickstart check` outside the checkout.
4. Check the notebook contract: **35 cells**, one notebook under `examples/`
   tracked in Git, no saved execution outputs, preserved C1/C2/C3 widgets and
   D1–D6 tests, no hardcoded developer paths or credentials.
5. Verify the workspace-relative CLI contract and relocation test, NWM
   RouteLink version labels and source integrity, and real GEOGLOWS VPU
   provenance. No ordinary unit test needs live AWS or multi-GB datasets.
6. Verify live NWM/USGS/GEOGLOWS providers and the three actual maps separately
   on an authorized machine; log remaining geometric/hydrologic uncertainties.

Before any PyPI publication, review licensing, authorship, package metadata,
Python 3.11+ compatibility, optional extras, sdist/wheel contents and CI.
Upstream maintainer approval is required for release scope. A tested source
branch is **not** an already approved PyPI or upstream release.

Stage only relevant package code, tests, docs and the **single official
`examples/streamflow_getter_package_demo.ipynb`**; never `git add .`.
Keep experimental ZIPs, local archives, credentials and generated outputs out
of the commit.
