"""Mock HTTP and real tiny NetCDF tests for generation-bound no-DA staging."""

from __future__ import annotations

import io
import json
from dataclasses import replace
from urllib.error import HTTPError

import numpy as np
import pytest
import xarray as xr

from streamflow_getter import nwm_bulk
from streamflow_getter.nwm.retrospective_bulk.continuation_plan import (
    iter_no_da_sources,
    plan_no_da_continuation,
)
from streamflow_getter.nwm.retrospective_bulk.continuation_sources import (
    MAX_NATIVE_SOURCE_BYTES,
    NoDASourceSnapshot,
    inspect_no_da_sources,
    stage_no_da_source,
    verify_staged_no_da_source,
)


class Response(io.BytesIO):
    def __init__(self, payload, url, *, method="GET", headers=None, status=200):
        super().__init__(payload)
        self.url = url
        self.method = method
        self.status = status
        self.read_sizes = []
        self.headers = {
            "Content-Length": str(len(payload)),
            "x-goog-generation": "1675216802111799",
            "ETag": '"source-etag"',
        }
        if headers is not None:
            self.headers.update(headers)

    def geturl(self):
        return self.url

    def read(self, size=-1):
        assert self.method != "HEAD", "Inventory read an object payload"
        assert 0 < size <= 1024**2, "Native transfer was not bounded"
        self.read_sizes.append(size)
        return super().read(size)


@pytest.fixture
def segment():
    return plan_no_da_continuation(
        "2023-02-01T01:00:00Z", "2023-02-01T02:00:00Z"
    ).segments[0]


@pytest.fixture
def source(segment):
    return next(iter_no_da_sources(segment))


def _native_payload(tmp_path, source, *, scale=None, ids=(101, 179, 4800002)):
    if scale is None:
        scale = np.float32(0.01)
    minute = int(
        np.datetime64(source.valid_time_utc.replace(tzinfo=None), "m").astype("int64")
    )
    units = {"units": "minutes since 1970-01-01 00:00:00 UTC"}
    data = xr.Dataset(
        {
            "streamflow": (
                "feature_id",
                np.array([0, -999900, 708], dtype=np.int32),
                {
                    "units": "m3 s-1",
                    "scale_factor": scale,
                    "add_offset": np.float32(0),
                    "_FillValue": np.int32(-999900),
                    "missing_value": np.int32(-999900),
                },
            )
        },
        coords={
            "feature_id": ("feature_id", np.array(ids, dtype=np.int32)),
            "time": ("time", np.array([minute], dtype=np.int32), units),
            "reference_time": (
                "reference_time",
                np.array([minute - 180], dtype=np.int32),
                units,
            ),
        },
        attrs={
            "NWM_version_number": "v2.2",
            "code_version": "v5.2.0-beta2",
            "model_configuration": "analysis_and_assimilation",
            "model_output_type": "channel_rt",
        },
    )
    path = tmp_path / "fixture.nc"
    data.to_netcdf(path, engine="h5netcdf")
    return path.read_bytes()


@pytest.fixture
def payload(tmp_path, source):
    return _native_payload(tmp_path, source)


@pytest.fixture
def snapshot(source, payload):
    return NoDASourceSnapshot(source, "1675216802111799", len(payload), '"source-etag"')


@pytest.fixture
def http(monkeypatch, payload):
    calls, responses = [], []

    def opener(request, timeout):
        calls.append((request.get_method(), request.full_url, timeout))
        response = Response(payload, request.full_url, method=request.get_method())
        responses.append(response)
        return response

    monkeypatch.setattr(nwm_bulk, "urlopen", opener)
    return calls, responses


def test_inventory_is_head_only_and_does_not_create_files(
    segment, http, tmp_path, snapshot
):
    before = tuple(tmp_path.iterdir())
    result = inspect_no_da_sources(segment)
    assert result == (snapshot,)
    assert http[0] == [("HEAD", snapshot.source.native_url, 60.0)]
    assert http[1][0].read_sizes == []
    assert tuple(tmp_path.iterdir()) == before


def test_inventory_24_hour_limit_rejects_before_http(monkeypatch):
    too_long = plan_no_da_continuation(
        "2023-02-02T01:00:00Z", "2023-02-03T02:00:00Z"
    ).segments[0]
    monkeypatch.setattr(
        nwm_bulk, "urlopen", lambda *a, **kw: pytest.fail("Unexpected HEAD")
    )
    with pytest.raises(ValueError, match="24 hours"):
        inspect_no_da_sources(too_long)


def test_modified_plan_rejected_before_http(segment, monkeypatch):
    monkeypatch.setattr(
        nwm_bulk, "urlopen", lambda *a, **kw: pytest.fail("Unexpected HEAD")
    )
    with pytest.raises(ValueError, match="validated plan"):
        inspect_no_da_sources(replace(segment, source_count=2))


@pytest.mark.parametrize("generation", ["", "0", "-1", "1.5", "wrong", "123 456"])
def test_head_rejects_invalid_generation(segment, payload, monkeypatch, generation):
    monkeypatch.setattr(
        nwm_bulk,
        "urlopen",
        lambda request, timeout: Response(
            payload,
            request.full_url,
            method="HEAD",
            headers={"x-goog-generation": generation},
        ),
    )
    with pytest.raises((ValueError, OSError), match="generation"):
        inspect_no_da_sources(segment)


@pytest.mark.parametrize(
    "headers,error",
    [
        ({"Content-Length": "0"}, "Content-Length"),
        ({"Content-Length": "invalid"}, "Content-Length"),
        ({"Content-Length": str(MAX_NATIVE_SOURCE_BYTES + 1)}, "128 MiB"),
        ({"ETag": ""}, "ETag"),
        ({"Content-Encoding": "gzip"}, "encoding"),
    ],
)
def test_head_rejects_invalid_size_etag_encoding(
    segment, payload, monkeypatch, headers, error
):
    monkeypatch.setattr(
        nwm_bulk,
        "urlopen",
        lambda request, timeout: Response(
            payload, request.full_url, method="HEAD", headers=headers
        ),
    )
    with pytest.raises((ValueError, OSError), match=error):
        inspect_no_da_sources(segment)


def test_inventory_fails_on_missing_hour_without_fallback(segment, monkeypatch):
    calls = []

    def missing(request, timeout):
        calls.append(request.full_url)
        raise HTTPError(request.full_url, 404, "Missing", {}, None)

    monkeypatch.setattr(nwm_bulk, "urlopen", missing)
    with pytest.raises(HTTPError):
        inspect_no_da_sources(segment)
    assert calls == [next(iter_no_da_sources(segment)).native_url]


def test_staging_pins_generation_preserves_science_and_has_real_receipt(
    snapshot, http, tmp_path
):
    staged = stage_no_da_source(snapshot, tmp_path / "native", [101, 179])
    assert http[0] == [("GET", snapshot.pinned_url, 60.0)]
    assert http[1][0].read_sizes
    assert staged.receipt.disposition == "published"
    assert staged.receipt.generation == snapshot.generation
    assert staged.receipt.size_bytes == snapshot.size_bytes
    assert staged.audit.reported_nwm_version == "v2.2"
    assert staged.audit.scheduled_operational_version == "2.1"
    assert staged.audit.version_discrepancy
    assert staged.audit.reference_to_valid_minutes == 180
    assert staged.audit.feature_alignment.extra_source_ids == (4800002,)
    assert staged.audit.remote_identity_verified is False
    assert staged.audit.source_identity_status == "unbound_local"
    record = json.loads(staged.receipt.manifest_path.read_text())
    assert record["kind"] == "nwm_native_no_da_analysis_t0"
    assert record["transport_binding"] == "gcs_generation_response_verified"
    assert record["source_snapshot"]["pinned_url"] == snapshot.pinned_url
    assert record["sha256"] == staged.audit.sha256
    assert record["contract"]["reported_nwm_version"] == "v2.2"
    assert verify_staged_no_da_source(staged, [101, 179]) == staged


def test_reuse_and_writer_verification_are_local_only(
    snapshot, http, tmp_path, monkeypatch
):
    first = stage_no_da_source(snapshot, tmp_path / "native", [101, 179])
    monkeypatch.setattr(
        nwm_bulk, "urlopen", lambda *a, **kw: pytest.fail("HTTP on reuse")
    )
    reused = stage_no_da_source(snapshot, tmp_path / "native", [101, 179])
    assert reused.receipt.disposition == "reused_local_only"
    assert reused.receipt.sha256 == first.receipt.sha256
    assert verify_staged_no_da_source(reused, [101, 179]) == reused


@pytest.mark.parametrize(
    "headers,status,url,error",
    [
        ({"x-goog-generation": "999999"}, 200, None, "generation"),
        ({"Content-Length": "1"}, 200, None, "Content-Length"),
        ({"ETag": '"other"'}, 200, None, "ETag"),
        ({"Content-Encoding": "gzip"}, 200, None, "encoding"),
        ({}, 206, None, "HTTP status"),
        ({}, 200, "https://example.org/wrong.nc", "pinned source URL"),
    ],
)
def test_get_mismatch_rejected_before_payload(
    snapshot, payload, tmp_path, monkeypatch, headers, status, url, error
):
    response = Response(
        payload, url or snapshot.pinned_url, headers=headers, status=status
    )
    monkeypatch.setattr(nwm_bulk, "urlopen", lambda *a, **kw: response)
    destination = tmp_path / "native"
    with pytest.raises((ValueError, OSError), match=error):
        stage_no_da_source(snapshot, destination, [101, 179])
    assert response.read_sizes == []
    assert list(destination.iterdir()) == []


@pytest.mark.parametrize("extra", [False, True])
def test_truncated_or_excess_payload_not_published(
    snapshot, payload, tmp_path, monkeypatch, extra
):
    wrong = payload + b"extra" if extra else payload[:-1]
    response = Response(
        wrong, snapshot.pinned_url, headers={"Content-Length": str(len(payload))}
    )
    monkeypatch.setattr(nwm_bulk, "urlopen", lambda *a, **kw: response)
    destination = tmp_path / "native"
    with pytest.raises(ValueError, match="shorter|exceeds"):
        stage_no_da_source(snapshot, destination, [101, 179])
    assert list(destination.iterdir()) == []


@pytest.mark.parametrize("change", ["generation", "size", "url"])
def test_changed_snapshot_never_reuses_or_overwrites(
    snapshot, http, tmp_path, monkeypatch, change
):
    staged = stage_no_da_source(snapshot, tmp_path / "native", [101, 179])
    modified = {
        "generation": replace(snapshot, generation="123456"),
        "size": replace(snapshot, size_bytes=snapshot.size_bytes + 1),
        "url": replace(
            snapshot,
            source=replace(snapshot.source, native_url="https://example.org/file.nc"),
        ),
    }[change]
    monkeypatch.setattr(
        nwm_bulk, "urlopen", lambda *a, **kw: pytest.fail("Unexpected HTTP")
    )
    before = staged.receipt.path.read_bytes()
    with pytest.raises((FileExistsError, ValueError), match="identity|snapshot"):
        stage_no_da_source(modified, tmp_path / "native", [101, 179])
    assert staged.receipt.path.read_bytes() == before


def test_tampered_file_and_forged_dataclass_rejected(snapshot, http, tmp_path):
    staged = stage_no_da_source(snapshot, tmp_path / "native", [101, 179])
    with pytest.raises(ValueError, match="fresh local audit"):
        verify_staged_no_da_source(
            replace(staged, audit=replace(staged.audit, version_discrepancy=False)),
            [101, 179],
        )
    with pytest.raises(FileExistsError, match="SHA-256"):
        verify_staged_no_da_source(
            replace(staged, receipt=replace(staged.receipt, sha256="0" * 64)),
            [101, 179],
        )
    content = bytearray(staged.receipt.path.read_bytes())
    content[-1] ^= 1
    staged.receipt.path.write_bytes(content)
    with pytest.raises(FileExistsError, match="SHA-256"):
        verify_staged_no_da_source(staged, [101, 179])


@pytest.mark.parametrize(
    "field,value",
    [
        ("schema", True),
        ("kind", "nwm_native_forecast_cycle"),
        ("transport_binding", "supplied_source_identity"),
    ],
)
def test_manifest_schema_and_transport_binding_rechecked(
    snapshot, http, tmp_path, field, value
):
    staged = stage_no_da_source(snapshot, tmp_path / "native", [101, 179])
    record = json.loads(staged.receipt.manifest_path.read_text())
    record[field] = value
    staged.receipt.manifest_path.write_text(json.dumps(record))
    with pytest.raises(FileExistsError, match="schema mismatch"):
        verify_staged_no_da_source(staged, [101, 179])


def test_scientific_manifest_recomputed_including_target_ids(snapshot, http, tmp_path):
    staged = stage_no_da_source(snapshot, tmp_path / "native", [101, 179])
    with pytest.raises(FileExistsError, match="scientific audit"):
        verify_staged_no_da_source(staged, [179, 101])
    record = json.loads(staged.receipt.manifest_path.read_text())
    record["contract"]["reported_nwm_version"] = "v2.1"
    staged.receipt.manifest_path.write_text(json.dumps(record))
    with pytest.raises(FileExistsError, match="scientific audit"):
        verify_staged_no_da_source(staged, [101, 179])


def test_missing_target_ids_refuse_publication(snapshot, http, tmp_path):
    destination = tmp_path / "native"
    with pytest.raises(ValueError, match="missing reference"):
        stage_no_da_source(snapshot, destination, [101, 999])
    assert list(destination.iterdir()) == []


def test_nonmatching_encoding_refuses_publication(source, tmp_path, monkeypatch):
    payload = _native_payload(tmp_path, source, scale=np.float32(0.02))
    snapshot = NoDASourceSnapshot(
        source, "1675216802111799", len(payload), '"source-etag"'
    )
    monkeypatch.setattr(
        nwm_bulk,
        "urlopen",
        lambda request, timeout: Response(payload, request.full_url),
    )
    destination = tmp_path / "native"
    with pytest.raises(ValueError, match="encoding"):
        stage_no_da_source(snapshot, destination, [101, 179])
    assert list(destination.iterdir()) == []


def test_interrupted_manifest_publication_leaves_detectable_orphan(
    snapshot, http, tmp_path, monkeypatch
):
    original = nwm_bulk.os.link

    def fail_manifest(source, destination):
        if str(destination).endswith(".manifest.json"):
            raise OSError("Injected crash before manifest publication")
        return original(source, destination)

    monkeypatch.setattr(nwm_bulk.os, "link", fail_manifest)
    destination = tmp_path / "native"
    with pytest.raises(OSError, match="Injected crash"):
        stage_no_da_source(snapshot, destination, [101, 179])
    assert (destination / snapshot.source.filename).is_file()
    assert not list(destination.glob("*.manifest.json"))
    monkeypatch.setattr(
        nwm_bulk, "urlopen", lambda *a, **kw: pytest.fail("HTTP for orphan")
    )
    with pytest.raises(FileExistsError, match="Incomplete"):
        stage_no_da_source(snapshot, destination, [101, 179])


def test_symlink_destination_and_receipt_paths_refused(
    snapshot, http, tmp_path, monkeypatch
):
    real = tmp_path / "real"
    real.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        stage_no_da_source(snapshot, linked, [101, 179])
    staged = stage_no_da_source(snapshot, real, [101, 179])
    backup = real / "original.nc"
    staged.receipt.path.rename(backup)
    staged.receipt.path.symlink_to(backup)
    monkeypatch.setattr(
        nwm_bulk, "urlopen", lambda *a, **kw: pytest.fail("HTTP for symlink")
    )
    with pytest.raises(FileExistsError, match="symlink"):
        verify_staged_no_da_source(staged, [101, 179])


@pytest.mark.parametrize("value", [True, 0, -1, float("nan"), float("inf"), "60"])
def test_invalid_timeout_rejected_before_network(segment, snapshot, monkeypatch, value):
    monkeypatch.setattr(
        nwm_bulk, "urlopen", lambda *a, **kw: pytest.fail("Unexpected HTTP")
    )
    with pytest.raises(ValueError, match="timeout"):
        inspect_no_da_sources(segment, timeout_seconds=value)
    with pytest.raises(ValueError, match="timeout"):
        stage_no_da_source(snapshot, "/unused", [101], timeout_seconds=value)


def test_invalid_reference_ids_fail_before_download(snapshot, monkeypatch, tmp_path):
    monkeypatch.setattr(
        nwm_bulk, "urlopen", lambda *a, **kw: pytest.fail("Unexpected HTTP")
    )
    destination = tmp_path / "native"
    with pytest.raises(ValueError, match="unique"):
        stage_no_da_source(snapshot, destination, [101, 101])
    assert not destination.exists()


def test_ancestor_symlink_is_rejected_before_download(snapshot, monkeypatch, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    monkeypatch.setattr(
        nwm_bulk, "urlopen", lambda *a, **kw: pytest.fail("Unexpected HTTP")
    )
    with pytest.raises(ValueError, match="traverse symlinks"):
        stage_no_da_source(snapshot, alias / "day" / "t01z", [101, 179])
    assert not (real / "day").exists()
