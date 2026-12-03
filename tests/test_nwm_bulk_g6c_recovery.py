"""Offline G6c tests: explicit orphan reconciliation without false provenance."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

import pytest

from streamflow_getter import nwm_bulk as bulk
from streamflow_getter import nwm_bulk_recovery as recovery
from streamflow_getter.operational_nwm import ForecastConfig

PAYLOAD = b"G6c verified synthetic native bytes"
HASH = hashlib.sha256(PAYLOAD).hexdigest()


class Response(io.BytesIO):
    status = 200

    def __init__(self, payload=PAYLOAD, generation="test-generation-g6c"):
        super().__init__(payload)
        self.headers = {
            "Content-Length": str(len(payload)),
            "x-goog-generation": generation,
            "ETag": '"g6c-synthetic-etag"',
        }


@pytest.fixture
def config():
    return ForecastConfig(date="2026-04-19", cycle=0, product="short_range", domain="conus")


@pytest.fixture
def fake_remote(monkeypatch):
    seen = []

    def fake_urlopen(request, timeout):
        seen.append(request.full_url)
        return Response()

    monkeypatch.setattr(bulk, "urlopen", fake_urlopen)
    monkeypatch.setattr(bulk, "_validate_native_source", lambda path, source: {"synthetic_bytes": path.read_bytes().hex()})
    monkeypatch.setattr(recovery, "_validate_native_source", bulk._validate_native_source)
    return seen


def paths(config, directory):
    source, = bulk.plan_native_bulk_leads(config, start_hour=1, end_hour=1)
    return directory / source.filename, directory / (source.filename + ".manifest.json")


def orphan(config, directory, content=PAYLOAD):
    data, manifest = paths(config, directory)
    data.write_bytes(content)
    return data, manifest


def test_orphan_recovery_requires_fresh_byte_identical_download(config, fake_remote, tmp_path, monkeypatch):
    data, manifest = orphan(config, tmp_path)
    recovered = recovery.recover_orphan_native_lead(config, 1, tmp_path, expected_sha256=HASH)
    assert recovered.disposition == "recovered_after_remote_revalidation"
    assert recovered.sha256 == HASH
    assert recovered.generation == "test-generation-g6c"
    assert recovered.path == data and recovered.manifest_path == manifest
    assert data.read_bytes() == PAYLOAD
    record = json.loads(manifest.read_text())
    assert record["status"] == "VERIFIED"
    assert record["generation"] == "test-generation-g6c"
    assert record["sha256"] == HASH
    assert len(fake_remote) == 1
    assert not list(tmp_path.glob("*.reverify-*"))
    monkeypatch.setattr(bulk, "urlopen", lambda *a, **k: pytest.fail("Should not redownload verified file"))
    result = bulk.stage_native_bulk_lead(config, 1, tmp_path, expected_sha256=HASH)
    assert result.disposition == "reused_local_only"


def test_bad_local_orphan_hash_fails_before_http(config, fake_remote, tmp_path):
    data, manifest = orphan(config, tmp_path, b"corrupted")
    with pytest.raises(ValueError, match="Orphan SHA-256"):
        recovery.recover_orphan_native_lead(config, 1, tmp_path, expected_sha256=HASH)
    assert data.read_bytes() == b"corrupted"
    assert not manifest.exists() and not fake_remote


def test_changed_remote_bytes_leave_original_orphan_intact(config, fake_remote, tmp_path, monkeypatch):
    data, manifest = orphan(config, tmp_path)
    monkeypatch.setattr(bulk, "urlopen", lambda request, timeout: Response(b"changed remotely"))
    with pytest.raises(ValueError, match="SHA-256 disagrees"):
        recovery.recover_orphan_native_lead(config, 1, tmp_path, expected_sha256=HASH)
    assert data.read_bytes() == PAYLOAD
    assert not manifest.exists()
    assert not list(tmp_path.glob("*.reverify-*"))


def test_http_failure_leaves_original_orphan_intact(config, fake_remote, tmp_path, monkeypatch):
    data, manifest = orphan(config, tmp_path)
    monkeypatch.setattr(bulk, "urlopen", lambda *args, **kwargs: (_ for _ in ()).throw(ConnectionResetError("connection lost")))
    with pytest.raises(ConnectionResetError, match="connection lost"):
        recovery.recover_orphan_native_lead(config, 1, tmp_path, expected_sha256=HASH)
    assert data.read_bytes() == PAYLOAD
    assert not manifest.exists()
    assert not list(tmp_path.glob("*.reverify-*"))


def test_rejects_existing_manifest_without_new_http(config, fake_remote, tmp_path):
    data, manifest = orphan(config, tmp_path)
    manifest.write_text("invalid, incomplete")
    with pytest.raises(FileExistsError, match="manifest already exists"):
        recovery.recover_orphan_native_lead(config, 1, tmp_path, expected_sha256=HASH)
    assert manifest.read_text() == "invalid, incomplete"
    assert not fake_remote


def test_rejects_missing_orphan_without_new_http(config, fake_remote, tmp_path):
    with pytest.raises(FileNotFoundError, match="No regular orphan"):
        recovery.recover_orphan_native_lead(config, 1, tmp_path, expected_sha256=HASH)
    assert not fake_remote


@pytest.mark.parametrize("bad", ["0" * 20, "A" * 64, None, 0, True])
def test_rejects_invalid_expected_hash(config, fake_remote, tmp_path, bad):
    orphan(config, tmp_path)
    with pytest.raises(ValueError, match="expected_sha256"):
        recovery.recover_orphan_native_lead(config, 1, tmp_path, expected_sha256=bad)
    assert not fake_remote


def test_symlinked_orphan_is_rejected_before_http(config, fake_remote, tmp_path):
    target = tmp_path / "real"
    target.write_bytes(PAYLOAD)
    data, _ = paths(config, tmp_path)
    data.symlink_to(target)
    with pytest.raises(FileExistsError, match="symlinked"):
        recovery.recover_orphan_native_lead(config, 1, tmp_path, expected_sha256=HASH)
    assert not fake_remote


def test_symlinked_destination_is_rejected_before_http(config, fake_remote, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    orphan(config, real)
    linked = tmp_path / "linked"
    linked.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match="non-symlink"):
        recovery.recover_orphan_native_lead(config, 1, linked, expected_sha256=HASH)
    assert not fake_remote


def test_changed_orphan_during_remote_revalidation_is_rejected(config, fake_remote, tmp_path, monkeypatch):
    data, manifest = orphan(config, tmp_path)
    normal_sha = recovery._sha256_file
    times = 0

    def modified_sha(path):
        nonlocal times
        times += 1
        if times == 2:
            data.write_bytes(b"new local bytes")
        return normal_sha(path)

    monkeypatch.setattr(recovery, "_sha256_file", modified_sha)
    with pytest.raises(ValueError, match="Orphan was changed"):
        recovery.recover_orphan_native_lead(config, 1, tmp_path, expected_sha256=HASH)
    assert data.read_bytes() == b"new local bytes"
    assert not manifest.exists()
    assert not list(tmp_path.glob("*.reverify-*"))


def test_mismatched_native_contract_is_blocked(config, fake_remote, tmp_path, monkeypatch):
    data, manifest = orphan(config, tmp_path)
    def contract(path, source):
        return {"synthetic": "ORPHAN" if path == data else "REMOTE"}
    monkeypatch.setattr(recovery, "_validate_native_source", contract)
    with pytest.raises(ValueError, match="Scientific contract differs"):
        recovery.recover_orphan_native_lead(config, 1, tmp_path, expected_sha256=HASH)
    assert data.read_bytes() == PAYLOAD and not manifest.exists()


def test_manifest_appearing_during_revalidation_is_not_overwritten(config, fake_remote, tmp_path, monkeypatch):
    data, manifest = orphan(config, tmp_path)
    original_validator = recovery._validate_native_source
    def inject(path, source):
        result = original_validator(path, source)
        if path != data and not manifest.exists():
            manifest.write_text("other writer")
        return result
    monkeypatch.setattr(recovery, "_validate_native_source", inject)
    with pytest.raises(FileExistsError, match="manifest appeared"):
        recovery.recover_orphan_native_lead(config, 1, tmp_path, expected_sha256=HASH)
    assert manifest.read_text() == "other writer"
    assert data.read_bytes() == PAYLOAD


def test_two_recovery_workers_cannot_overwrite_manifest(config, fake_remote, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    data, manifest = orphan(config, tmp_path)
    barrier = Barrier(2)
    normal_validator = recovery._validate_native_source

    def wait_during_revalidation(path, source):
        result = normal_validator(path, source)
        if path != data:
            barrier.wait(timeout=5)
        return result

    monkeypatch.setattr(recovery, "_validate_native_source", wait_during_revalidation)

    def worker(_):
        try:
            return recovery.recover_orphan_native_lead(config, 1, tmp_path, expected_sha256=HASH)
        except FileExistsError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(worker, (1, 2)))

    assert sum(isinstance(item, bulk.NativeBulkReceipt) for item in results) == 1
    assert sum(isinstance(item, FileExistsError) for item in results) == 1
    assert json.loads(manifest.read_text())["sha256"] == HASH
    assert data.read_bytes() == PAYLOAD
    assert not list(tmp_path.glob("*.reverify-*"))
