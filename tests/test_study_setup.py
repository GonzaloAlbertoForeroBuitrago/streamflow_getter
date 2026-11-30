"""Offline setup and path-safety tests; no NOAA or GEOGLOWS requests."""

import json
from pathlib import Path

import pytest

from streamflow_getter.study_setup import (
    StudyConfiguration,
    locate_config_file,
    main,
    write_study_configuration,
)


def test_explicit_config_and_paths_are_resolved_relative_to_config(tmp_path):
    root = tmp_path / "configuration"
    root.mkdir()
    (root / "route.nc").write_bytes(b"test")
    (root / "hydro.gdb").mkdir()
    (root / "streams").mkdir()
    path = root / "study.json"
    path.write_text(
        json.dumps(
            {
                "routelink": "route.nc",
                "hydrofabric": "hydro.gdb",
                "workspace": "workspace",
                "geoglows_data_dir": "streams",
                "USGS_API_KEY": "not-for-logs",
            }
        )
    )
    setup = StudyConfiguration.load(path)
    assert Path(setup.settings["routelink"]) == root / "route.nc"
    assert setup.geoglows_dir == root / "streams"
    assert setup.settings["USGS_API_KEY"] == "not-for-logs"
    assert "not-for-logs" not in setup.summary()
    assert sum(s.present for s in setup.check()) == 2
    setup.require_core()


def test_legacy_lookup_and_environment_precedence(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    legacy = (
        tmp_path
        / "Documents/streamflow_getter_guide_install/streamflow_getter_config.json"
    )
    legacy.parent.mkdir(parents=True)
    legacy.write_text("{}")
    assert locate_config_file() == legacy
    special = tmp_path / "special.json"
    monkeypatch.setenv("STREAMFLOW_GETTER_CONFIG", str(special))
    assert locate_config_file() == special
    assert locate_config_file(legacy) == legacy


def test_missing_config_is_actionable(tmp_path):
    with pytest.raises(FileNotFoundError, match="NOTEBOOK_SETUP.md"):
        StudyConfiguration.load(tmp_path / "absent.json")


def test_core_missing_reports_but_optional_geoglows_does_not_block(tmp_path):
    path = tmp_path / "study.json"
    path.write_text(json.dumps({"routelink": "nothing.nc", "hydrofabric": "no.gdb"}))
    setup = StudyConfiguration.load(path)
    assert len(setup.check()) == 4
    with pytest.raises(FileNotFoundError, match="Missing core study resources"):
        setup.require_core()


def test_config_write_is_exclusive_and_includes_only_paths(tmp_path):
    route = tmp_path / "route.nc"
    hydro = tmp_path / "hydro.gdb"
    route.write_bytes(b"route")
    hydro.mkdir()
    config = tmp_path / "local" / "study.json"
    created = write_study_configuration(
        config,
        routelink=route,
        hydrofabric=hydro,
        workspace=tmp_path / "output",
        geoglows_dir=tmp_path / "geoglows",
    )
    assert created == config
    assert (tmp_path / "output" / "results").is_dir()
    assert (tmp_path / "output" / "reference_cache").is_dir()
    payload = json.loads(created.read_text())
    assert payload["routelink"] == str(route)
    assert "USGS_API_KEY" not in payload
    with pytest.raises(FileExistsError):
        write_study_configuration(
            config, routelink=route, hydrofabric=hydro, workspace=tmp_path / "output"
        )
    assert main(["check", "--config", str(config)]) == 0


def test_configured_missing_audit_is_required(tmp_path):
    route = tmp_path / "route.nc"
    route.write_bytes(b"abc")
    hydro = tmp_path / "hydro.gdb"
    hydro.mkdir()
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "routelink": str(route),
                "hydrofabric": str(hydro),
                "routelink_audit_manifest": str(tmp_path / "missing.json"),
            }
        )
    )
    with pytest.raises(FileNotFoundError, match="RouteLink audit"):
        StudyConfiguration.load(config).require_core()
