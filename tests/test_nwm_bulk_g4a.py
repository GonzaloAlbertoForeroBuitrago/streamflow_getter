"""G4a offline source planning, atomic publication and no-network regression tests."""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import io
import json
from pathlib import Path

import pytest

from streamflow_getter.operational_nwm import ForecastConfig
from streamflow_getter import nwm_bulk as bulk


class FakeHTTP(io.BytesIO):
    status = 200
    def __init__(self, payload=b"small native file", *, headers=None, status=200):
        super().__init__(payload)
        self.status = status
        self.headers = headers if headers is not None else {
            "Content-Length": str(len(payload)),
            "x-goog-generation": "1776563247086166",
            "ETag": '"etag-example"',
        }


@pytest.fixture
def config():
    return ForecastConfig(date="2026-04-19", cycle=0, product="short_range", domain="conus")


@pytest.fixture
def network_offline(monkeypatch):
    payload = b"small native file"
    calls = []
    def opener(request, timeout):
        calls.append((request.full_url, timeout, request.get_header("Accept-encoding")))
        return FakeHTTP(payload)
    monkeypatch.setattr(bulk, "urlopen", opener)
    monkeypatch.setattr(bulk, "_validate_native_source", lambda path, source: {"test_checked": path.read_bytes() == payload})
    return payload, calls


def test_plan_reuses_forecast_config(config):
    sources = bulk.plan_native_bulk_leads(config, start_hour=1, end_hour=3)
    assert [s.lead_hour for s in sources] == [1, 2, 3]
    assert sources[0].filename == config.filename(1)
    assert sources[0].native_url == config.native_url(1)
    assert sources[0].expected_nwm_version == "3.0"
    assert all(s.domain == "conus" for s in sources)


def test_invalid_config_rejected():
    with pytest.raises(TypeError, match="ForecastConfig"):
        bulk.plan_native_bulk_leads("not-config")


@pytest.mark.parametrize("bad_hour", [0, -1, 19, 1.5, True])
def test_invalid_lead_rejected(config, bad_hour):
    with pytest.raises((TypeError, ValueError)):
        bulk.stage_native_bulk_lead(config, bad_hour, "/unused")


def test_publishes_manifest_and_verified_bytes(config, network_offline, tmp_path):
    payload, calls = network_offline
    digest = hashlib.sha256(payload).hexdigest()
    result = bulk.stage_native_bulk_lead(config, 1, tmp_path, expected_sha256=digest)
    assert result.disposition == "published"
    assert result.sha256 == digest
    assert result.path.read_bytes() == payload
    assert result.generation == "1776563247086166"
    record = json.loads(result.manifest_path.read_text())
    assert record["status"] == "VERIFIED"
    assert record["source"]["lead_hour"] == 1
    assert record["contract"]["test_checked"] is True
    assert calls[0][0] == config.native_url(1)
    assert not list(tmp_path.glob(".*.part"))


def test_reuses_only_verified_local_result(config, network_offline, tmp_path, monkeypatch):
    payload, _ = network_offline
    result = bulk.stage_native_bulk_lead(config, 1, tmp_path)
    monkeypatch.setattr(bulk, "urlopen", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("No network on reuse")))
    reused = bulk.stage_native_bulk_lead(config, 1, tmp_path)
    assert reused.disposition == "reused_local_only"
    assert reused.sha256 == hashlib.sha256(payload).hexdigest()


def test_rejects_tampered_existing_data(config, network_offline, tmp_path):
    result = bulk.stage_native_bulk_lead(config, 1, tmp_path)
    result.path.write_bytes(b"modified")
    with pytest.raises(FileExistsError, match="SHA-256|size"):
        bulk.stage_native_bulk_lead(config, 1, tmp_path)


def test_orphan_data_file_never_overwritten(config, network_offline, tmp_path):
    source, = bulk.plan_native_bulk_leads(config)
    existing = tmp_path / source.filename
    existing.write_bytes(b"ORPHAN")
    with pytest.raises(FileExistsError, match="incomplete"):
        bulk.stage_native_bulk_lead(config, 1, tmp_path)
    assert existing.read_bytes() == b"ORPHAN"


@pytest.mark.parametrize("headers, message", [
    ({"Content-Length": "7"}, "generation"),
    ({"x-goog-generation": "generation"}, "Content-Length"),
    ({"x-goog-generation": "generation", "Content-Length": "invalid"}, "Content-Length"),
    ({"x-goog-generation": "generation", "Content-Length": "4"}, "exceeds"),
    ({"x-goog-generation": "generation", "Content-Length": "100"}, "shorter"),
    ({"x-goog-generation": "generation", "Content-Length": "7", "Content-Encoding": "gzip"}, "encoding"),
])
def test_invalid_response_rejected_and_no_partial(config, monkeypatch, tmp_path, headers, message):
    monkeypatch.setattr(bulk, "urlopen", lambda *a, **kw: FakeHTTP(b"1234567", headers=headers))
    monkeypatch.setattr(bulk, "_validate_native_source", lambda *a: {"valid": True})
    with pytest.raises((OSError, ValueError), match=message):
        bulk.stage_native_bulk_lead(config, 1, tmp_path)
    assert not list(tmp_path.iterdir())


def test_http_error_rejected(config, monkeypatch, tmp_path):
    monkeypatch.setattr(bulk, "urlopen", lambda *a, **kw: FakeHTTP(b"bytes", status=206))
    with pytest.raises(OSError, match="HTTP status"):
        bulk.stage_native_bulk_lead(config, 1, tmp_path)
    assert not list(tmp_path.iterdir())


def test_wrong_known_checksum_rejected(config, network_offline, tmp_path):
    with pytest.raises(ValueError, match="SHA-256"):
        bulk.stage_native_bulk_lead(config, 1, tmp_path, expected_sha256="0" * 64)
    assert not list(tmp_path.iterdir())


def test_scientifically_invalid_file_rejected(config, network_offline, tmp_path, monkeypatch):
    monkeypatch.setattr(bulk, "_validate_native_source", lambda *a: (_ for _ in ()).throw(ValueError("Wrong UTC")))
    with pytest.raises(ValueError, match="Wrong UTC"):
        bulk.stage_native_bulk_lead(config, 1, tmp_path)
    assert not list(tmp_path.iterdir())


def test_missing_manifest_or_file_rejected(config, network_offline, tmp_path):
    result = bulk.stage_native_bulk_lead(config, 1, tmp_path)
    result.manifest_path.unlink()
    with pytest.raises(FileExistsError, match="incomplete"):
        bulk.stage_native_bulk_lead(config, 1, tmp_path)


def test_symlink_existing_destination_rejected(config, network_offline, tmp_path):
    source, = bulk.plan_native_bulk_leads(config)
    original = tmp_path / "real.bin"
    original.write_bytes(b"unchanged")
    (tmp_path / source.filename).symlink_to(original)
    with pytest.raises(FileExistsError, match="symlink"):
        bulk.stage_native_bulk_lead(config, 1, tmp_path)
    assert original.read_bytes() == b"unchanged"


def test_bad_expected_hash_rejected_before_http(config, network_offline, tmp_path):
    with pytest.raises(ValueError, match="expected_sha256"):
        bulk.stage_native_bulk_lead(config, 1, tmp_path, expected_sha256="abc")
    assert not list(tmp_path.iterdir())


def test_reused_hash_must_match_expected(config, network_offline, tmp_path):
    bulk.stage_native_bulk_lead(config, 1, tmp_path)
    with pytest.raises(FileExistsError, match="SHA-256"):
        bulk.stage_native_bulk_lead(config, 1, tmp_path, expected_sha256="0" * 64)


def test_report_is_source_scoped(config, network_offline, tmp_path):
    result = bulk.stage_native_bulk_lead(config, 1, tmp_path)
    record = json.loads(result.manifest_path.read_text())
    assert record["source"] == asdict(bulk.plan_native_bulk_leads(config)[0])


def _synthetic_raw_dataset(config, *, lead=1, version="v3.0", product=None):
    import numpy as np
    import xarray as xr
    epoch = 29609280
    return xr.Dataset(
        data_vars={
            "streamflow": ("feature_id", np.array([0, -999900, 708], dtype=np.int32), {
                "_FillValue": np.int32(-999900), "missing_value": np.int32(-999900),
                "scale_factor": np.float32(0.01), "add_offset": np.float32(0),
                "units": "m3 s-1",
            }),
        },
        coords={
            "feature_id": ("feature_id", np.array([101, 179, 180], dtype=np.int64)),
            "time": ("time", np.array([epoch + lead * 60], dtype=np.int32), {
                "units": "minutes since 1970-01-01 00:00:00 UTC",
            }),
            "reference_time": ("reference_time", np.array([epoch], dtype=np.int32), {
                "units": "minutes since 1970-01-01 00:00:00 UTC",
            }),
        },
        attrs={
            "NWM_version_number": version,
            "model_configuration": product or config.product,
            "model_output_type": "channel_rt",
        },
    )


def test_real_scientific_contract_validation_synthetic(config, monkeypatch, tmp_path):
    import xarray as xr
    from contextlib import nullcontext
    dataset = _synthetic_raw_dataset(config)
    called = {}
    def fake_open(path, **kwargs):
        called.update(kwargs)
        return nullcontext(dataset)
    monkeypatch.setattr(xr, "open_dataset", fake_open)
    source, = bulk.plan_native_bulk_leads(config)
    result = bulk._validate_native_source(tmp_path / "mock.nc", source)
    assert result["feature_count"] == 3
    assert result["missing_value"] == -999900
    assert result["raw_dtype"] == "int32"
    assert result["scale_dtype"] == "float32"
    assert called["cache"] is False
    assert called["decode_cf"] is False


@pytest.mark.parametrize("variation, message", [
    ("wrong_version", "version"),
    ("wrong_lead", "valid time|UTC|forecast"),
    ("wrong_product", "configuration"),
])
def test_scientific_source_mismatch_rejected(config, monkeypatch, tmp_path, variation, message):
    import xarray as xr
    from contextlib import nullcontext
    dataset = _synthetic_raw_dataset(
        config, lead=2 if variation == "wrong_lead" else 1,
        version="v2.1" if variation == "wrong_version" else "v3.0",
        product="medium_range" if variation == "wrong_product" else None,
    )
    monkeypatch.setattr(xr, "open_dataset", lambda path, **kw: nullcontext(dataset))
    source, = bulk.plan_native_bulk_leads(config)
    with pytest.raises(ValueError, match=message):
        bulk._validate_native_source(tmp_path / "mock.nc", source)
