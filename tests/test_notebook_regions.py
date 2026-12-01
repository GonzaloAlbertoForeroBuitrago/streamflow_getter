"""A station in another VPU must never reuse the Texas example's map."""

import sys
from pathlib import Path
from types import SimpleNamespace

import nbformat
import pytest

from streamflow_getter.study_setup import StudyConfiguration


def _region_cell():
    notebook = nbformat.read(
        Path(__file__).resolve().parents[1]
        / "examples/streamflow_getter_package_demo.ipynb",
        as_version=4,
    )
    return next(c.source for c in notebook.cells if c.id == "geoglows-e7-area")


def _namespace(tmp_path, *, detected=714, override=None):
    return {
        "comparison": SimpleNamespace(
            metadata={"geoglows": {"vpu": detected}},
            ids={"geoglows": 760637998},
        ),
        "GEOGLOWS_VPU": override,
        "setup": SimpleNamespace(geoglows_dir=tmp_path),
        "sys": sys,
    }


def test_new_region_prints_matching_preparation_without_using_old_region(
    tmp_path, capsys
):
    # A previous region is present, but cannot stand in for the chosen river.
    old_region = tmp_path / "streams_715.gpkg"
    old_region.write_bytes(b"deliberately not a geopackage")
    namespace = _namespace(tmp_path)
    exec(compile(_region_cell(), "C3", "exec"), namespace)
    assert namespace["region"] == "714"
    assert namespace["GEOGLOWS_GEOMETRY_FILE"] == tmp_path / "streams_714.gpkg"
    assert namespace["neighbor_exploration"] is None
    output = capsys.readouterr().out
    assert "discover --vpu 714" in output
    assert "fetch --vpu 714" in output
    assert "streams_714.gpkg" in output
    assert "C1/C2 and the retrieved discharge remain available" in output
    assert not (tmp_path / "streams_714.gpkg").exists()
    assert old_region.read_bytes() == b"deliberately not a geopackage"


def test_explicit_wrong_region_is_rejected_before_map_preparation(tmp_path):
    namespace = _namespace(tmp_path, detected=714, override=715)
    with pytest.raises(ValueError, match="differs from selected river VPU 714"):
        exec(compile(_region_cell(), "C3", "exec"), namespace)


def test_missing_region_does_not_guess_from_river_id(tmp_path, capsys):
    namespace = _namespace(tmp_path, detected=None)
    exec(compile(_region_cell(), "C3", "exec"), namespace)
    assert namespace["region"] is None
    assert namespace["neighbor_exploration"] is None
    assert namespace["GEOGLOWS_GEOMETRY_FILE"] is None
    assert "no authoritative VPU" in capsys.readouterr().out
    assert not list(tmp_path.iterdir())


def test_setup_before_river_selection_requires_only_core_inputs(tmp_path):
    route = tmp_path / "RouteLink.nc"
    route.write_bytes(b"availability fixture")
    hydro = tmp_path / "hydrofabric.gdb"
    hydro.mkdir()
    setup = StudyConfiguration(
        file=tmp_path / "study.json",
        settings={"routelink": str(route), "hydrofabric": str(hydro)},
        geoglows_dir=tmp_path / "geoglows",
    )
    setup.require_core(vpu=None)
    resources = setup.check(vpu=None)
    assert {item.name for item in resources} == {"RouteLink", "NWM Hydrofabric"}
    assert all(item.present and item.required_for_core for item in resources)
    assert "determined from the selected river" in setup.summary(vpu=None)
    assert len(setup.check(vpu=714)) == 4
