"""Single public notebook structure, source code safety and setup guidance."""

import ast
from pathlib import Path

import nbformat


def test_official_notebook_is_clean_and_portable():
    repo = Path(__file__).resolve().parents[1]
    path = repo / "examples/streamflow_getter_package_demo.ipynb"
    notebook = nbformat.read(path, as_version=4)
    nbformat.validate(notebook)
    required_cells = {
        "quickstart-smoke",
        "session-setup",
        "research-settings",
        "init-backend",
        "reference-retrieve",
        "retro-r4-download",
        "retro-r4-open",
        "retro-r4-query",
        "retro-r4-plot",
        "history-download",
        "history-query",
        "history-plot",
    }
    identifiers = [cell.id for cell in notebook.cells]
    assert len(identifiers) == len(set(identifiers))
    assert required_cells <= set(identifiers)
    assert not any(
        c.get("outputs") or c.get("execution_count") is not None
        for c in notebook.cells
        if c.cell_type == "code"
    )
    markdown = "\n".join(c.source for c in notebook.cells if c.cell_type == "markdown")
    assert "streamflow_getter_package_demo_maps_first.ipynb" not in markdown
    assert "/Users/gonzalo/" not in markdown
    assert "docs/NOTEBOOK_SETUP.md" in markdown
    code = "\n".join(c.source for c in notebook.cells if c.cell_type == "code")
    assert "/Users/gonzalo/" not in code
    for item in (
        "StudyConfiguration",
        "prepare_topology_index",
        "GeoglowsNeighborExplorer",
    ):
        assert item in code
    for cell in notebook.cells:
        if cell.cell_type == "code":
            ast.parse(cell.source)


def test_map_cells_remain_consecutive_and_diagnostics_preserved():
    repo = Path(__file__).resolve().parents[1]
    notebook = nbformat.read(
        repo / "examples/streamflow_getter_package_demo.ipynb", as_version=4
    )
    cells = {c.id: i for i, c in enumerate(notebook.cells)}
    assert cells["fixed-map"] < cells["explorer-map"] < cells["geoglows-e7-plot"]
    assert cells["geoglows-e7-plot"] < cells["e1-access"]
    for cell_id in (
        "e1-access",
        "e2-network",
        "e3-cache",
        "e4-parquet",
        "e5-overlap",
        "e6-offline",
    ):
        assert cell_id in cells
    assert (
        cells["retro-r4-download"]
        < cells["retro-r4-open"]
        < cells["retro-r4-query"]
        < cells["retro-r4-plot"]
        < cells["history-download"]
        < cells["history-query"]
        < cells["history-plot"]
    )
