"""Offline regression tests for opt-in portable workspace configurations."""

import json
import shutil
from pathlib import Path

import pytest

from streamflow_getter.study_setup import (
    StudyConfiguration,
    main,
    write_study_configuration,
)


def _prepare_workspace(base: Path):
    root = base / "streamflow_getter_workspace"
    network = root / "troute-lab" / "repro" / "network_stats" / "data"
    network.mkdir(parents=True)
    routelink = network / "RouteLink_CONUS.nc"
    routelink.write_bytes(b"fixture")
    manifest = network / "routelink_sources.json"
    manifest.write_text('{"schema":"test"}', encoding="utf-8")
    hydro = root / "troute-lab" / "data" / "NWM_v3_hydrofabric.gdb"
    hydro.mkdir(parents=True)
    geoglows = root / "data" / "geoglows"
    geoglows.mkdir(parents=True)
    return root, routelink, manifest, hydro, geoglows


def test_relative_config_survives_moving_entire_workspace(tmp_path):
    root, route, manifest, hydro, geoglows = _prepare_workspace(tmp_path)
    config = root / "config" / "study.json"
    write_study_configuration(
        config,
        routelink=route,
        hydrofabric=hydro,
        workspace=root / "results",
        geoglows_dir=geoglows,
        routelink_audit_manifest=manifest,
        relative_paths=True,
    )
    payload = json.loads(config.read_text(encoding="utf-8"))
    assert set(payload) == {
        "routelink",
        "hydrofabric",
        "workspace",
        "geoglows_data_dir",
        "routelink_audit_manifest",
    }
    assert all(not Path(path).is_absolute() for path in payload.values())
    assert all(path.startswith("../") for path in payload.values())
    old = StudyConfiguration.load(config)
    old.require_core()
    assert old.geoglows_dir == geoglows

    moved = tmp_path / "relocated" / root.name
    moved.parent.mkdir()
    shutil.copytree(root, moved)
    new_config = moved / "config" / "study.json"
    new = StudyConfiguration.load(new_config)
    new.require_core()
    assert (
        Path(new.settings["routelink"])
        == moved / "troute-lab/repro/network_stats/data/RouteLink_CONUS.nc"
    )
    assert Path(new.settings["routelink_audit_manifest"]).is_file()
    assert new.geoglows_dir == moved / "data/geoglows"
    assert Path(new.settings["workspace"]) == moved / "results"


def test_relative_config_rejects_paths_outside_workspace(tmp_path):
    root, _route, _, hydro, geoglows = _prepare_workspace(tmp_path)
    outside = tmp_path / "outside" / "input.nc"
    outside.parent.mkdir()
    outside.write_bytes(b"fixture")
    config = root / "config" / "study.json"
    with pytest.raises(ValueError, match="inside"):
        write_study_configuration(
            config,
            routelink=outside,
            hydrofabric=hydro,
            workspace=root / "results",
            geoglows_dir=geoglows,
            relative_paths=True,
        )
    assert not config.exists()


def test_cli_relative_path_flag_and_existing_file_protection(tmp_path):
    root, route, manifest, hydro, geo = _prepare_workspace(tmp_path)
    config = root / "config" / "study.json"
    args = [
        "init",
        "--config",
        str(config),
        "--routelink",
        str(route),
        "--hydrofabric",
        str(hydro),
        "--workspace",
        str(root / "results"),
        "--geoglows-dir",
        str(geo),
        "--routelink-sources-manifest",
        str(manifest),
        "--relative-paths",
    ]
    assert main(args) == 0
    assert not Path(json.loads(config.read_text())["routelink"]).is_absolute()
    with pytest.raises(FileExistsError):
        main(args)


def test_official_notebook_workspace_quickstart_contract():
    """The user guide remains portable and retains all reference-map sections."""
    import ast

    import nbformat

    repo = Path(__file__).resolve().parents[1]
    notebook = nbformat.read(
        repo / "examples/streamflow_getter_package_demo.ipynb", as_version=4
    )
    nbformat.validate(notebook)
    assert len({cell.id for cell in notebook.cells}) == len(notebook.cells)
    markdown = "\n".join(
        cell.source for cell in notebook.cells if cell.cell_type == "markdown"
    )
    assert "streamflow_getter_workspace" in markdown
    assert "--relative-paths" in markdown
    assert "--routelink-sources-manifest" in markdown
    assert "/Users/gonzalo/" not in markdown
    ids = {cell.id: number for number, cell in enumerate(notebook.cells)}
    assert ids["quickstart-smoke"] < ids["session-setup"]
    assert ids["fixed-map"] < ids["explorer-map"] < ids["geoglows-e7-plot"]
    assert ids["geoglows-e7-plot"] < ids["e1-access"] < ids["e6-offline"]
    assert ids["e6-offline"] < ids["retro-r4-download"] < ids["history-download"]
    assert (
        "StudyConfiguration.load(workspace_config"
        in notebook.cells[ids["session-setup"]].source
    )
    for cell in notebook.cells:
        if cell.cell_type == "code":
            ast.parse(cell.source)
            assert not cell.outputs and cell.execution_count is None
