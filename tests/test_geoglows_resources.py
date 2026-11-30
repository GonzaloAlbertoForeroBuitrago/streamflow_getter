"""Offline GEOGLOWS acquisition/index tests with mock S3 and synthetic GIS."""

import hashlib
import io
import json
import sys
import types

import pytest

from streamflow_getter.geoglows.resources import (
    _validated_remote_path,
    discover_streams_geopackage,
    download_streams_geopackage,
    prepare_topology_index,
    vpu_code,
)


@pytest.mark.parametrize("bad", [True, -715, 71, "715/other", "../", "A15", "715 "])
def test_invalid_vpu_rejected(bad):
    with pytest.raises(ValueError):
        vpu_code(bad)


def test_discovery_rejects_nonunique_and_missing():
    class Storage:
        def __init__(self, keys):
            self.keys = keys

        def find(self, prefix):
            assert prefix == "geoglows-v2/hydrography"
            return self.keys

    key = "geoglows-v2/hydrography/some_folder/streams_715.gpkg"
    assert discover_streams_geopackage(715, filesystem=Storage([key])) == f"s3://{key}"
    with pytest.raises(LookupError):
        discover_streams_geopackage(715, filesystem=Storage([]))
    with pytest.raises(LookupError):
        discover_streams_geopackage(715, filesystem=Storage([key, key]))


def test_wrong_bucket_or_vpu_rejected():
    with pytest.raises(ValueError):
        _validated_remote_path(
            "s3://someone-else/hydrography/streams_715.gpkg", vpu=715
        )
    with pytest.raises(ValueError):
        _validated_remote_path(
            "s3://geoglows-v2/hydrography/x/streams_111.gpkg", vpu=715
        )
    with pytest.raises(ValueError):
        _validated_remote_path(
            "s3://geoglows-v2/hydrography/../streams_715.gpkg", vpu=715
        )


def test_download_checks_size_and_hash_and_does_not_overwrite(tmp_path, monkeypatch):
    data = b"geoglows fixture" * 41

    class Storage:
        def info(self, key):
            return {"size": len(data), "ETag": '"dummy-etag"'}

        def open(self, key, mode):
            assert key.endswith("streams_715.gpkg") and mode == "rb"
            return io.BytesIO(data)

    monkeypatch.setitem(
        sys.modules, "s3fs", types.SimpleNamespace(S3FileSystem=lambda **kw: Storage())
    )
    key = "s3://geoglows-v2/hydrography/vpu715/streams_715.gpkg"
    destination = download_streams_geopackage(
        key, tmp_path, vpu=715, expected_sha256=hashlib.sha256(data).hexdigest()
    )
    assert destination.read_bytes() == data
    record = json.loads(destination.with_suffix(".gpkg.source.json").read_text())
    assert record["source_uri"] == key and record["bytes"] == len(data)
    assert record["sha256"] == hashlib.sha256(data).hexdigest()
    with pytest.raises(FileExistsError):
        download_streams_geopackage(key, tmp_path, vpu=715)


def test_failed_checksum_does_not_publish_file(tmp_path, monkeypatch):
    data = b"not expected data"

    class Storage:
        def info(self, key):
            return {"size": len(data)}

        def open(self, key, mode):
            return io.BytesIO(data)

    monkeypatch.setitem(
        sys.modules, "s3fs", types.SimpleNamespace(S3FileSystem=lambda **kw: Storage())
    )
    with pytest.raises(IOError, match="SHA-256"):
        download_streams_geopackage(
            "s3://geoglows-v2/hydrography/streams_715.gpkg",
            tmp_path,
            expected_sha256="a" * 64,
        )
    assert not (tmp_path / "streams_715.gpkg").exists()


def test_missing_network_file_does_not_create_index(tmp_path):
    with pytest.raises(FileNotFoundError):
        prepare_topology_index(tmp_path / "streams_715.gpkg")


def test_mismatched_geoglows_region_is_rejected_before_index(tmp_path):
    pyogrio = pytest.importorskip("pyogrio")
    geopandas = pytest.importorskip("geopandas")
    shapely = pytest.importorskip("shapely")

    wrong_region = geopandas.GeoDataFrame(
        {
            "LINKNO": [101],
            "DSLINKNO": [-1],
            "DSContArea": [1_000_000.0],
            "VPUCode": [716],  # Contents do not match streams_715.gpkg.
            "geometry": [shapely.LineString([(0, 0), (1, 0)])],
        },
        geometry="geometry",
        crs="EPSG:4326",
    )
    source = tmp_path / "streams_715.gpkg"
    pyogrio.write_dataframe(wrong_region, source, driver="GPKG")
    with pytest.raises(ValueError, match="VPUCode does not match"):
        prepare_topology_index(source)
    assert not (tmp_path / "streams_715_topology.parquet").exists()


def test_real_gpkg_to_parquet_preserves_native_metadata(tmp_path):
    pytest.importorskip("pyarrow")
    pyogrio = pytest.importorskip("pyogrio")
    geopandas = pytest.importorskip("geopandas")
    shapely = pytest.importorskip("shapely")
    import pandas as pd

    network = geopandas.GeoDataFrame(
        {
            "LINKNO": [101, 102, 103],
            "DSLINKNO": [103, 103, -1],
            "DSContArea": [1_000_000.0, 2_000_000.0, 3_100_000.0],
            "USContArea": [900_000.0, 1_900_000.0, 3_000_000.0],
            "VPUCode": [715, 715, 715],
            "geometry": [
                shapely.LineString([(0, 0), (1, 0)]),
                shapely.LineString([(0, 1), (1, 1)]),
                shapely.LineString([(1, 0), (2, 0)]),
            ],
        },
        geometry="geometry",
        crs="EPSG:4326",
    )
    source = tmp_path / "streams_715.gpkg"
    pyogrio.write_dataframe(network, source, driver="GPKG")
    saved = prepare_topology_index(source)
    table = pd.read_parquet(saved)
    assert set(("LINKNO", "DSLINKNO", "DSContArea")) <= set(table)
    assert "geometry" not in table.columns
    assert table["LINKNO"].tolist() == [101, 102, 103]
    assert table["DSContArea"].tolist() == [1_000_000, 2_000_000, 3_100_000]
    manifest = json.loads(saved.with_suffix(".parquet.source.json").read_text())
    assert manifest["row_count"] == 3
    assert manifest["source_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert prepare_topology_index(source) == saved
