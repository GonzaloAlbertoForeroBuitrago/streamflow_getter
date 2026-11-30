"""Offline acceptance for portable version-matched RouteLink registration."""

import hashlib
import io
import json
import shutil
import tarfile

import pytest

from streamflow_getter.routelink_resources import (
    SOURCES_SCHEMA,
    build_sources_manifest,
    validate_sources_manifest,
)
from streamflow_getter.versioned_routelink import VersionedRouteLinkResolver


@pytest.fixture
def official_like_sources(tmp_path):
    root = tmp_path / "network"
    root.mkdir()
    route30 = root / "RouteLinks_NWM_3.0.17.tar.gz"
    route31 = root / "RouteLinks_NWM_3.1.6.tar.gz"
    for path, version, upstream in (
        (route30, "3.0.17", 200),
        (route31, "3.1.6", 201),
    ):
        contents = (
            f"# version: NWM {version}\n"
            "nwm_feature_id,usgs_site_code\n"
            "3586192,08165500\n"
            f"{upstream},08165300\n"
        ).encode()
        with tarfile.open(path, "w:gz") as archive:
            member = tarfile.TarInfo("csv/RouteLink_CONUS.csv")
            member.size = len(contents)
            archive.addfile(member, io.BytesIO(contents))
    return route30, route31, root / "routelink_sources.json"


def test_sources_manifest_is_portable_after_folder_move(
    official_like_sources, tmp_path
):
    route30, route31, out = official_like_sources
    written = build_sources_manifest(route30, route31, out)
    manifest = json.loads(written.read_text())
    assert manifest["schema"] == SOURCES_SCHEMA
    assert manifest["sources"]["route30"]["path"] == route30.name
    assert manifest["sources"]["route31"]["path"] == route31.name
    assert "inventory_path" not in manifest
    assert manifest["sources"]["route30"]["embedded_network_version"] == "3.0"
    assert manifest["sources"]["route31"]["embedded_network_version"] == "3.1"
    provenance = validate_sources_manifest(written)
    assert set(provenance) == {"3.0", "3.1"}
    moved = tmp_path / "elsewhere" / "new_network"
    moved.parent.mkdir()
    shutil.move(str(written.parent), moved)
    resolver = VersionedRouteLinkResolver.from_audit_manifest(moved / out.name)
    assert resolver.resolve("08165300", "3.0").feature_id == 200
    assert resolver.resolve("08165300", "3.1").feature_id == 201


def test_checksum_tamper_fails_closed(official_like_sources):
    route30, route31, out = official_like_sources
    build_sources_manifest(route30, route31, out)
    route31.write_bytes(route31.read_bytes() + b"tampered")
    with pytest.raises(ValueError, match="SHA-256 differs"):
        validate_sources_manifest(out)


def test_wrong_embedded_version_is_rejected(official_like_sources):
    route30, route31, out = official_like_sources
    route31.write_bytes(route30.read_bytes())
    with pytest.raises(ValueError, match="identical"):
        build_sources_manifest(route30, route31, out)
    # Different bytes but an embedded 3.0 tag must also be rejected.
    raw = b"# version: NWM 3.0.1\nnwm_feature_id,usgs_site_code\n999,08165500\n"
    with tarfile.open(route31, "w:gz") as archive:
        member = tarfile.TarInfo("RouteLink_CONUS.csv")
        member.size = len(raw)
        archive.addfile(member, io.BytesIO(raw))
    with pytest.raises(ValueError, match="Embedded RouteLink version"):
        build_sources_manifest(route30, route31, out)


def test_files_outside_manifest_directory_are_rejected(official_like_sources, tmp_path):
    route30, route31, out = official_like_sources
    different = tmp_path / "different"
    different.mkdir()
    outside = different / "elsewhere.json"
    with pytest.raises(ValueError, match="outside"):
        build_sources_manifest(route30, route31, outside)
    assert not outside.exists()
    assert not out.exists()


def test_never_overwrites_existing_manifest(official_like_sources):
    route30, route31, out = official_like_sources
    build_sources_manifest(route30, route31, out)
    original = out.read_bytes()
    with pytest.raises(FileExistsError):
        build_sources_manifest(route30, route31, out)
    assert out.read_bytes() == original


def test_existing_legacy_audit_still_supported(official_like_sources):
    route30, route31, out = official_like_sources
    payload = {
        "schema": "streamflow_getter.routelink_inventory_audit.v1",
        "sources": {
            label: {
                "path": str(path.resolve()),
                "expected_network_version": version,
                "file_integrity": {
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                },
            }
            for label, version, path in (
                ("route30", "3.0", route30),
                ("route31", "3.1", route31),
            )
        },
    }
    out.write_text(json.dumps(payload))
    resolver = VersionedRouteLinkResolver.from_audit_manifest(out)
    assert resolver.resolve("08165500", "3.0").feature_id == 3586192


def test_declared_only_version_is_not_raised_to_embedded_evidence(
    official_like_sources,
):
    route30, route31, out = official_like_sources
    # CSV without the embedded version can be registered but remains declared_only.
    raw = b"nwm_feature_id,usgs_site_code\n3586192,08165500\n"
    with tarfile.open(route30, "w:gz") as archive:
        member = tarfile.TarInfo("RouteLink_CONUS.csv")
        member.size = len(raw)
        archive.addfile(member, io.BytesIO(raw))
    build_sources_manifest(route30, route31, out)
    provenance = validate_sources_manifest(out)
    assert provenance["3.0"]["network_version_evidence"] == "declared_only"


def test_cli_sources_and_manifest(official_like_sources, capsys):
    from streamflow_getter.routelink_resources import main

    route30, route31, out = official_like_sources
    assert main(["sources"]) == 0
    assert "3.0" in capsys.readouterr().out
    assert (
        main(
            [
                "manifest",
                "--route30",
                str(route30),
                "--route31",
                str(route31),
                "--out",
                str(out),
            ]
        )
        == 0
    )
    assert main(["check", "--manifest", str(out)]) == 0
    assert "PASS: RouteLink 3.0" in capsys.readouterr().out


def test_portable_manifest_rejects_parent_directory_traversal(official_like_sources):
    route30, route31, out = official_like_sources
    build_sources_manifest(route30, route31, out)
    payload = json.loads(out.read_text())
    payload["sources"]["route30"]["path"] = "../../escaped.tar.gz"
    out.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="leaves its manifest folder"):
        validate_sources_manifest(out)


def test_study_setup_cli_accepts_portable_manifest_alias(
    official_like_sources, tmp_path
):
    from streamflow_getter.study_setup import main

    route30, route31, out = official_like_sources
    build_sources_manifest(route30, route31, out)
    hydrofabric = tmp_path / "NWM_v3_hydrofabric.gdb"
    hydrofabric.mkdir()
    config = tmp_path / "local_config" / "study.json"
    assert (
        main(
            [
                "init",
                "--config",
                str(config),
                "--routelink",
                str(route31),
                "--hydrofabric",
                str(hydrofabric),
                "--workspace",
                str(tmp_path / "workspace"),
                "--routelink-sources-manifest",
                str(out),
            ]
        )
        == 0
    )
    saved = json.loads(config.read_text())
    assert saved["routelink_audit_manifest"] == str(out)
