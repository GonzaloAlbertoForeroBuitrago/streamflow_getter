"""Network-free acceptance tests for version-aware RouteLink mapping."""

import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest

from streamflow_getter.versioned_routelink import (
    RouteLinkSource,
    VersionedRouteLinkResolver,
)


@pytest.fixture
def routelinks(tmp_path):
    route30 = tmp_path / "RouteLinks.tar"
    route31 = tmp_path / "RouteLink_CONUS.csv"
    header = "feature_id,nwm_feature_id,usgs_site_code\n"
    csv30 = (
        "# version: NWM 3.0.17\n"
        + header
        + "999,123,08165500\n"  # Never use feature_id 999 as NWM ID.
        + "2,200,08165300\n"  # Reassigned reach in 3.1.
        + "3,300,01484695\n"  # Native 3.0 only.
        + "4,444,07144470\n"  # Ambiguous in 3.0.
        + "5,445,07144470\n"
    ).encode()
    with tarfile.open(route30, "w") as archive:
        member = tarfile.TarInfo("csv/RouteLink_CONUS.csv")
        member.size = len(csv30)
        archive.addfile(member, io.BytesIO(csv30))
    route31.write_text(
        "# version: NWM 3.1.6\n"
        + header
        + "1,123,08165500\n"
        + "2,201,08165300\n"
        + "3,999,07143310\n"
        + "4,555,07144470\n"
    )
    manifest = tmp_path / "audit.json"
    manifest.write_text(
        json.dumps(
            {
                "schema": "streamflow_getter.routelink_inventory_audit.v1",
                "sources": {
                    "route30": {
                        "path": str(route30),
                        "expected_network_version": "3.0",
                        "file_integrity": {
                            "sha256": hashlib.sha256(route30.read_bytes()).hexdigest()
                        },
                    },
                    "route31": {
                        "path": str(route31),
                        "expected_network_version": "3.1",
                        "file_integrity": {
                            "sha256": hashlib.sha256(route31.read_bytes()).hexdigest()
                        },
                    },
                },
            }
        )
    )
    return manifest


def test_native_version_has_priority_when_ids_differ(routelinks):
    resolver = VersionedRouteLinkResolver.from_audit_manifest(routelinks)
    a = resolver.resolve("08165300", "3.0")
    b = resolver.resolve("08165300", "3.1")
    assert (a.feature_id, b.feature_id) == (200, 201)
    assert a.version_matched and b.version_matched
    assert a.candidate_ids_by_version == {"3.0": (200,), "3.1": (201,)}
    assert a.source_sha256 is not None


def test_preserves_reach_column_and_leading_zeroes(routelinks):
    resolver = VersionedRouteLinkResolver.from_audit_manifest(routelinks)
    result = resolver.resolve("08165500", "3.0")
    assert result.feature_id == 123
    assert result.gage_id == "08165500"
    assert result.selection_method == "version_matched"
    assert not result.warnings


def test_no_cross_version_fallback_by_default(routelinks):
    resolver = VersionedRouteLinkResolver.from_audit_manifest(routelinks)
    result = resolver.resolve("07143310", "3.0")
    assert result.feature_id is None
    assert result.selection_method == "missing_native"


def test_explicit_cross_version_is_provisional(routelinks):
    resolver = VersionedRouteLinkResolver.from_audit_manifest(routelinks)
    result = resolver.resolve("07143310", "3.0", policy="exploratory")
    assert result.feature_id == 999
    assert result.routelink_version == "3.1"
    assert result.selection_method == "cross_version_provisional"
    assert not result.version_matched
    assert result.warnings


def test_absent_in_both_stays_missing(routelinks):
    resolver = VersionedRouteLinkResolver.from_audit_manifest(routelinks)
    result = resolver.resolve("01700000", "3.0", policy="exploratory")
    assert result.feature_id is None
    assert result.selection_method == "missing_all"


def test_ambiguous_native_cannot_be_overridden(routelinks):
    resolver = VersionedRouteLinkResolver.from_audit_manifest(routelinks)
    result = resolver.resolve("07144470", "3.0", policy="exploratory")
    assert result.feature_id is None
    assert result.selection_method == "ambiguous_native"


def test_unregistered_version_fails_closed(routelinks):
    resolver = VersionedRouteLinkResolver.from_audit_manifest(routelinks)
    with pytest.raises(ValueError, match="No registered RouteLink"):
        resolver.resolve("08165500", "2.1")


def test_audit_checksum_detects_changed_source(routelinks):
    payload = json.loads(routelinks.read_text())
    Path(payload["sources"]["route30"]["path"]).write_bytes(b"tampered")
    with pytest.raises(ValueError, match="SHA-256 differs"):
        VersionedRouteLinkResolver.from_audit_manifest(routelinks)


def test_manifest_metadata_includes_source_evidence(routelinks):
    resolver = VersionedRouteLinkResolver.from_audit_manifest(routelinks)
    assert resolver.provenance["3.0"]["embedded_network_version"] == "3.0"
    assert resolver.provenance["3.1"]["embedded_network_version"] == "3.1"
    assert resolver.registered_versions == ("3.0", "3.1")
    assert resolver.resolve("08165300", "3.0").to_dict()["feature_id"] == 200


def test_embedded_version_conflict_rejected(tmp_path):
    fake = tmp_path / "RouteLink_CONUS.csv"
    fake.write_text("# version: NWM 3.1\nnwm_feature_id,usgs_site_code\n1,08165500\n")
    source = RouteLinkSource("3.0", fake, hashlib.sha256(fake.read_bytes()).hexdigest())
    with pytest.raises(ValueError, match="Embedded RouteLink version"):
        VersionedRouteLinkResolver([source])


def test_route30_only_is_provisional_for_31(routelinks):
    resolver = VersionedRouteLinkResolver.from_audit_manifest(routelinks)
    strict = resolver.resolve("01484695", "3.1")
    exploratory = resolver.resolve("01484695", "3.1", policy="exploratory")
    assert strict.feature_id is None
    assert exploratory.feature_id == 300
    assert exploratory.routelink_version == "3.0"
    assert not exploratory.version_matched


def test_conflicting_audit_version_label_rejected(routelinks):
    payload = json.loads(routelinks.read_text())
    payload["sources"]["route30"]["expected_network_version"] = "3.1"
    routelinks.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="incorrect version label"):
        VersionedRouteLinkResolver.from_audit_manifest(routelinks)
