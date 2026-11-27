"""Offline regression checks for opt-in version-matched RouteLink in StreamflowStudy."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile

import pytest

from streamflow_getter import station_comparison as study_module
from streamflow_getter.versioned_routelink import VersionedRouteLinkResolver


@pytest.fixture
def settings(tmp_path):
    route30 = tmp_path / "RouteLinks.tar"
    route31 = tmp_path / "RouteLink_CONUS.csv"
    csv30 = (
        b"# version: NWM 3.0.17\n"
        b"feature_id,nwm_feature_id,usgs_site_code\n"
        b"1,941030323,07142680\n"
        b"2,40000,08165500\n"
        b"3,30000,07100000\n"
        b"4,30001,07100000\n"
    )
    with tarfile.open(route30, "w") as archive:
        member = tarfile.TarInfo("CONUS/RouteLink_CONUS.csv")
        member.size = len(csv30)
        archive.addfile(member, io.BytesIO(csv30))
    route31.write_text(
        "# version: NWM 3.1.6\n"
        "feature_id,nwm_feature_id,usgs_site_code\n"
        "1,22076543,07142680\n"
        "2,40000,08165500\n"
        "3,80000,07111111\n"
    )
    manifest = tmp_path / "audit.json"
    manifest.write_text(
        json.dumps(
            {
                "schema": "streamflow_getter.routelink_inventory_audit.v1",
                "sources": {
                    label: {
                        "path": str(path),
                        "expected_network_version": version,
                        "file_integrity": {
                            "sha256": hashlib.sha256(path.read_bytes()).hexdigest()
                        },
                    }
                    for label, version, path in (
                        ("route30", "3.0", route30),
                        ("route31", "3.1", route31),
                    )
                },
            }
        )
    )
    return {
        "workspace": str(tmp_path / "workspace"),
        "hydrofabric": str(tmp_path / "fake.gdb"),
        "routelink": str(route31),
        "routelink_audit_manifest": str(manifest),
    }


def test_matching_native_index_excludes_ambiguous_and_reassigned(settings):
    compatible, path, mapping, provenance = study_module._load_route_index(
        settings, "3.0"
    )
    assert compatible
    assert path.name == "RouteLinks.tar"
    assert mapping["07142680"] == 941030323
    assert mapping["08165500"] == 40000
    assert "07100000" not in mapping  # two conflicting native reaches
    assert "07111111" not in mapping  # exclusive to 3.1
    assert provenance["network_version"] == "3.0"
    assert provenance["exact_subrelease_date_verified"] is False
    assert provenance["sha256_kind"] == "source_file_bytes"
    assert provenance["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_31_native_index_keeps_31_assignment(settings):
    compatible, path, mapping, provenance = study_module._load_route_index(
        settings, "3.1"
    )
    assert compatible and path.name == "RouteLink_CONUS.csv"
    assert mapping["07142680"] == 22076543
    assert mapping["07111111"] == 80000
    assert provenance["network_version"] == "3.1"


def test_unregistered_version_fails_closed(settings):
    with pytest.raises(ValueError, match="No registered RouteLink"):
        study_module._load_route_index(settings, "2.1")


def test_study_routes_station_with_native_nwm_version(settings, monkeypatch):
    monkeypatch.setattr(study_module, "validate_hydrofabric_crs", lambda _path: None)
    monkeypatch.setattr(
        study_module,
        "fetch_usgs_monitoring_location",
        lambda gage, **_kwargs: {
            "source_id": gage,
            "longitude": -97.0,
            "latitude": 36.0,
        },
    )
    monkeypatch.setattr(
        study_module.StreamflowStudy, "_retrieve", lambda self, **kw: kw
    )
    study = study_module.StreamflowStudy(
        settings,
        reference_utc="2025-07-04T06:00:00Z",
        nwm_version="3.0",
        cross_version_policy="strict",
        auto_save=False,
    )
    result = study.compare_station("07142680")
    assert result["nwm_id"] == 941030323
    assert result["method"] == "routelink_exact_compatible"
    assert study.provenance["network_version"] == "3.0"
    assert study.crosswalk_compatible is True


def test_no_provisional_fallback_until_per_station_metadata_is_safe(
    settings, monkeypatch
):
    monkeypatch.setattr(study_module, "validate_hydrofabric_crs", lambda _path: None)
    monkeypatch.setattr(
        study_module,
        "fetch_usgs_monitoring_location",
        lambda _gage, **_kwargs: {"longitude": -97.0, "latitude": 36.0},
    )
    monkeypatch.setattr(
        study_module.StreamflowStudy, "_retrieve", lambda self, **kw: kw
    )
    study = study_module.StreamflowStudy(
        settings,
        reference_utc="2025-07-04T06:00:00Z",
        nwm_version="3.0",
        cross_version_policy="exploratory",
        auto_save=False,
    )
    # The lower-level resolver knows the provisional candidate; the study
    # must not label one as compatible in station output until it can store
    # that candidate's original version per station.
    assert (
        VersionedRouteLinkResolver.from_audit_manifest(
            settings["routelink_audit_manifest"]
        )
        .resolve("07111111", "3.0", policy="exploratory")
        .feature_id
        == 80000
    )
    output = study.compare_station("07111111")
    assert output["nwm_id"] is None
    assert output["method"] == "no_compatible_routelink"
