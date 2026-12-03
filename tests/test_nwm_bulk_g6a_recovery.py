"""G6a offline failure injection against the real G4a/G4b publication logic.

Tests use tiny in-memory HTTP responses and temporary directories, never
real NWM downloads or files.  This is a supplementary hardening suite,
not a replacement for the full repository tests or live crash recovery.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import hashlib
import io
import json
from pathlib import Path
from threading import Barrier

import pytest

from streamflow_getter import nwm_bulk as bulk
from streamflow_getter import nwm_bulk_cycle as cycle
from streamflow_getter.operational_nwm import ForecastConfig

PAYLOAD = b"verified synthetic NWM file bytes, not real NetCDF"


class HTTPResponse(io.BytesIO):
    status = 200

    def __init__(self, payload=PAYLOAD):
        super().__init__(payload)
        self.headers = {
            "Content-Length": str(len(payload)),
            "x-goog-generation": "synthetic-generation-123",
            "ETag": '"synthetic-etag"',
        }


@pytest.fixture
def config():
    return ForecastConfig(date="2026-04-19", cycle=0,
                          product="short_range", domain="conus")


@pytest.fixture
def remote(monkeypatch):
    calls = []

    def open_synthetic(request, timeout):
        calls.append(request.full_url)
        return HTTPResponse()

    monkeypatch.setattr(bulk, "urlopen", open_synthetic)
    monkeypatch.setattr(
        bulk, "_validate_native_source",
        lambda path, source: {"raw_bytes_verified": path.read_bytes() == PAYLOAD},
    )
    return calls


def _paths(config, root):
    (source,) = bulk.plan_native_bulk_leads(config)
    path = root / source.filename
    return path, root / (source.filename + ".manifest.json")


def test_verified_publication_and_reuse_never_redownloads(config, remote, tmp_path, monkeypatch):
    first = bulk.stage_native_bulk_lead(config, 1, tmp_path,
                                        expected_sha256=hashlib.sha256(PAYLOAD).hexdigest())
    assert first.disposition == "published"
    assert json.loads(first.manifest_path.read_text())["status"] == "VERIFIED"
    monkeypatch.setattr(bulk, "urlopen", lambda *args, **kwargs: pytest.fail("reused file requested HTTP"))
    second = bulk.stage_native_bulk_lead(config, 1, tmp_path)
    assert second.disposition == "reused_local_only"
    assert len(remote) == 1
    assert second.sha256 == first.sha256


def test_midstream_connection_reset_cleans_unpublished_temporary_files(config, remote, tmp_path, monkeypatch):
    class DisconnectedHTTP(HTTPResponse):
        def read(self, size=-1):
            if self.tell() >= 7:
                raise ConnectionResetError("synthetic connection reset")
            return super().read(min(7, size) if size > 0 else 7)

    monkeypatch.setattr(bulk, "urlopen", lambda *args, **kwargs: DisconnectedHTTP())
    with pytest.raises(ConnectionResetError, match="synthetic connection reset"):
        bulk.stage_native_bulk_lead(config, 1, tmp_path)
    data, manifest = _paths(config, tmp_path)
    assert not data.exists() and not manifest.exists()
    assert list(tmp_path.iterdir()) == []

    monkeypatch.setattr(bulk, "urlopen", lambda *args, **kwargs: HTTPResponse())
    recovered = bulk.stage_native_bulk_lead(config, 1, tmp_path)
    assert recovered.disposition == "published"
    assert recovered.path.read_bytes() == PAYLOAD


def test_manifest_publish_interruption_leaves_blocked_orphan_not_false_success(config, remote, tmp_path, monkeypatch):
    original_link = bulk.os.link

    def injected_link(source, destination, *args, **kwargs):
        if str(destination).endswith(".manifest.json"):
            raise OSError("synthetic interruption after data publication")
        return original_link(source, destination, *args, **kwargs)

    monkeypatch.setattr(bulk.os, "link", injected_link)
    with pytest.raises(OSError, match="synthetic interruption"):
        bulk.stage_native_bulk_lead(config, 1, tmp_path)
    data, manifest = _paths(config, tmp_path)
    assert data.read_bytes() == PAYLOAD
    assert not manifest.exists()
    assert not list(tmp_path.glob(".*.part"))

    monkeypatch.setattr(bulk.os, "link", original_link)
    with pytest.raises(FileExistsError, match="incomplete"):
        bulk.stage_native_bulk_lead(config, 1, tmp_path)
    assert not manifest.exists(), "orphan must not be silently marked VERIFIED"


def test_racing_destination_never_overwritten(config, remote, tmp_path, monkeypatch):
    data, manifest = _paths(config, tmp_path)
    intruder = b"OTHER PROCESS DATA"

    def side_effect_http(request, timeout):
        data.write_bytes(intruder)
        return HTTPResponse()

    monkeypatch.setattr(bulk, "urlopen", side_effect_http)
    with pytest.raises(FileExistsError, match="not overwritten"):
        bulk.stage_native_bulk_lead(config, 1, tmp_path)
    assert data.read_bytes() == intruder
    assert not manifest.exists()
    assert not list(tmp_path.glob(".*.part"))


def test_symlinked_destination_directory_is_rejected_before_http(config, remote, tmp_path, monkeypatch):
    real_destination = tmp_path / "real"
    real_destination.mkdir()
    linked_destination = tmp_path / "linked"
    linked_destination.symlink_to(real_destination, target_is_directory=True)
    monkeypatch.setattr(bulk, "urlopen", lambda *args, **kwargs: pytest.fail("unexpected HTTP"))
    with pytest.raises(ValueError, match="symlinked native bulk destination"):
        bulk.stage_native_bulk_lead(config, 1, linked_destination)
    assert not list(real_destination.iterdir())


def test_two_cooperating_stagers_cannot_overwrite_same_target(config, remote, tmp_path, monkeypatch):
    barrier = Barrier(2)

    def barrier_validator(path, source):
        assert path.read_bytes() == PAYLOAD
        barrier.wait(timeout=5)
        return {"raw_bytes_verified": True}

    monkeypatch.setattr(bulk, "_validate_native_source", barrier_validator)

    def worker(_):
        try:
            return bulk.stage_native_bulk_lead(config, 1, tmp_path)
        except FileExistsError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(worker, (0, 1)))
    successful = [item for item in results if isinstance(item, bulk.NativeBulkReceipt)]
    conflicts = [item for item in results if isinstance(item, FileExistsError)]
    assert len(successful) == len(conflicts) == 1
    data, manifest = _paths(config, tmp_path)
    assert data.read_bytes() == PAYLOAD
    assert json.loads(manifest.read_text())["sha256"] == hashlib.sha256(PAYLOAD).hexdigest()
    assert not list(tmp_path.glob(".*.part"))


def test_cycle_manifest_collision_does_not_overwrite_original(tmp_path, monkeypatch):
    path = tmp_path / "cycle_f001_f002.manifest.json"
    first = {"status": "VERIFIED", "cycle": "original"}
    assert cycle._write_manifest_exclusive(path, first) == "published_cycle"
    assert cycle._write_manifest_exclusive(path, first) == "reused_verified_cycle"
    before = path.read_bytes()
    with pytest.raises(FileExistsError, match="differs"):
        cycle._write_manifest_exclusive(path, {"status": "VERIFIED", "cycle": "different"})
    assert path.read_bytes() == before
    assert not list(tmp_path.glob(".*.part"))


def test_cycle_manifest_collision_during_publication_is_exclusive(tmp_path, monkeypatch):
    path = tmp_path / "cycle_f001_f002.manifest.json"
    winner = {"status": "VERIFIED", "cycle": "other-writer"}
    original_link = cycle.os.link

    def competing_publication(pending, destination, *args, **kwargs):
        path.write_text(json.dumps(winner))
        raise FileExistsError("simulated race")

    monkeypatch.setattr(cycle.os, "link", competing_publication)
    with pytest.raises(FileExistsError, match="appeared"):
        cycle._write_manifest_exclusive(path, {"status": "VERIFIED", "cycle": "ours"})
    assert json.loads(path.read_text()) == winner
    assert not list(tmp_path.glob(".*.part"))
    monkeypatch.setattr(cycle.os, "link", original_link)
