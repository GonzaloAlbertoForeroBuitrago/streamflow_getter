"""Fully offline G4b cycle staging tests: no network, no big data files."""

from dataclasses import asdict, replace
import hashlib
import json

import numpy as np
import pytest

from streamflow_getter.operational_nwm import ForecastConfig
from streamflow_getter import nwm_bulk_cycle as cycle
from streamflow_getter.nwm_bulk import NativeBulkReceipt, plan_native_bulk_leads
from streamflow_getter.nwm_bulk_contract import NativeChannelContract


@pytest.fixture
def config():
    return ForecastConfig(date="2026-04-19", cycle=0, product="short_range", domain="conus")


def contract(hour, **changes):
    factor = np.float32(0.01)
    item = NativeChannelContract(
        feature_count=3,
        ordered_feature_sha256=hashlib.sha256(np.array([101,179,181],dtype='<i8').tobytes()).hexdigest(),
        nwm_version="v3.0",
        units="m3 s-1",
        raw_dtype="int32",
        missing_value=-999900,
        scale_dtype="float32",
        scale_bits_hex=factor.tobytes().hex(),
        offset_dtype="float32",
        offset_bits_hex=np.float32(0).tobytes().hex(),
        reference_minutes=29609280,
        valid_minutes=29609280 + 60 * hour,
    )
    return replace(item, **changes)


@pytest.fixture
def fake_stage(monkeypatch, config):
    calls = []
    mutators = {}
    forced_fail = set()

    def invoke(_config, lead, destination, *, expected_sha256=None, timeout_seconds=60):
        if lead in forced_fail:
            raise OSError(f"synthetic interrupted transfer: {lead}")
        assert _config == config
        source = plan_native_bulk_leads(config, start_hour=lead, end_hour=lead)[0]
        destination.mkdir(parents=True, exist_ok=True)
        data = f"fake native data for lead={lead}".encode()
        digest = hashlib.sha256(data).hexdigest()
        if expected_sha256 is not None and expected_sha256 != digest:
            raise ValueError("Expected SHA mismatch")
        path = destination / source.filename
        manifest_path = destination / (source.filename + ".manifest.json")
        disposition = "reused_local_only" if path.is_file() else "published"
        if not path.is_file():
            path.write_bytes(data)
            payload = {
                "source": asdict(source),
                "status": "VERIFIED",
                "sha256": digest,
                "size_bytes": len(data),
                "contract": asdict(mutators.get(lead, contract(lead))),
            }
            manifest_path.write_text(json.dumps(payload))
        calls.append((lead, expected_sha256, disposition))
        return NativeBulkReceipt(
            disposition=disposition, path=path, manifest_path=manifest_path,
            size_bytes=len(data), sha256=digest,
            generation=f"generation-{lead}", etag=f"etag-{lead}",
        )

    monkeypatch.setattr(cycle, "stage_native_bulk_lead", invoke)
    return calls, mutators, forced_fail


def test_publishes_verified_multilead_manifest(config, fake_stage, tmp_path):
    calls, _, _ = fake_stage
    result = cycle.stage_native_bulk_cycle(config, tmp_path, start_hour=1, end_hour=3)
    assert result.disposition == "published_cycle"
    assert result.manifest_path.name == "cycle_f001_f003.manifest.json"
    assert result.feature_count == 3
    assert len(result.lead_receipts) == 3
    assert [x[0] for x in calls] == [1, 2, 3]
    saved = json.loads(result.manifest_path.read_text())
    assert saved["status"] == "VERIFIED"
    assert saved["network"]["ordered_feature_sha256"] == contract(1).ordered_feature_sha256
    assert [row["valid_minutes"] for row in saved["leads"]] == [29609340, 29609400, 29609460]
    assert saved["simulation"]["expected_nwm_version"] == "3.0"
    assert saved["total_source_bytes"] == sum(x.size_bytes for x in result.lead_receipts)
    assert not list(tmp_path.glob(".*.part"))


def test_repeated_cycle_is_reused_and_files_are_not_rewritten(config, fake_stage, tmp_path):
    calls, _, _ = fake_stage
    first = cycle.stage_native_bulk_cycle(config, tmp_path, start_hour=1, end_hour=2)
    before = first.manifest_path.read_bytes()
    second = cycle.stage_native_bulk_cycle(config, tmp_path, start_hour=1, end_hour=2)
    assert second.disposition == "reused_verified_cycle"
    assert first.manifest_path.read_bytes() == before
    assert [x[2] for x in calls] == ["published", "published", "reused_local_only", "reused_local_only"]


def test_one_lead_valid_for_existing_g4a_smoke(config, fake_stage, tmp_path):
    result = cycle.stage_native_bulk_cycle(config, tmp_path, start_hour=1, end_hour=1)
    assert result.manifest_path.name == "cycle_f001_f001.manifest.json"
    assert len(result.lead_receipts) == 1


@pytest.mark.parametrize("changes,fragment", [
    ({"ordered_feature_sha256": "0"*64}, "ordered_feature_sha256"),
    ({"feature_count": 4}, "feature_count"),
    ({"reference_minutes": 29609279}, "reference_minutes"),
    ({"scale_bits_hex": "ffffffff"}, "scale_bits_hex"),
    ({"missing_value": -999999}, "missing_value"),
    ({"valid_minutes": 29609280}, "offset"),
])
def test_cycle_rejects_incompatible_leads(config, fake_stage, tmp_path, changes, fragment):
    _, mutators, _ = fake_stage
    mutators[2] = contract(2, **changes)
    with pytest.raises(ValueError, match=fragment):
        cycle.stage_native_bulk_cycle(config, tmp_path, start_hour=1, end_hour=2)
    assert not (tmp_path / "cycle_f001_f002.manifest.json").exists()


def test_interrupted_second_lead_keeps_verified_first_and_resumes(config, fake_stage, tmp_path):
    calls, _, forced_fail = fake_stage
    forced_fail.add(2)
    with pytest.raises(OSError, match="interrupted"):
        cycle.stage_native_bulk_cycle(config, tmp_path, start_hour=1, end_hour=3)
    assert not list(tmp_path.glob("cycle_*.manifest.json"))
    assert calls == [(1, None, "published")]
    forced_fail.clear()
    done = cycle.stage_native_bulk_cycle(config, tmp_path, start_hour=1, end_hour=3)
    assert done.disposition == "published_cycle"
    assert calls[1][2] == "reused_local_only"


def test_expected_hash_is_passed_for_matching_lead(config, fake_stage, tmp_path):
    calls, _, _ = fake_stage
    h = hashlib.sha256(b"fake native data for lead=1").hexdigest()
    cycle.stage_native_bulk_cycle(
        config, tmp_path, start_hour=1, end_hour=2, expected_sha256_by_lead={1:h},
    )
    assert calls[0][1] == h
    assert calls[1][1] is None


@pytest.mark.parametrize("hashes", [{0:"0"*64}, {3:"0"*64}, {1:"bad"}, {True:"0"*64}, ["not_mapping"]])
def test_invalid_hashes_fail_before_any_staging(config, fake_stage, tmp_path, hashes):
    calls, _, _ = fake_stage
    with pytest.raises((ValueError, TypeError)):
        cycle.stage_native_bulk_cycle(config, tmp_path, start_hour=1, end_hour=2, expected_sha256_by_lead=hashes)
    assert calls == []


def test_invalid_forecast_hours_rejected_before_any_staging(config, fake_stage, tmp_path):
    calls, _, _ = fake_stage
    with pytest.raises(ValueError):
        cycle.stage_native_bulk_cycle(config, tmp_path, start_hour=0, end_hour=4)
    assert calls == []


def test_tampered_existing_cycle_manifest_is_not_overwritten(config, fake_stage, tmp_path):
    result = cycle.stage_native_bulk_cycle(config, tmp_path, start_hour=1, end_hour=2)
    result.manifest_path.write_text('{"status":"FAILED"}')
    with pytest.raises(FileExistsError, match="differs"):
        cycle.stage_native_bulk_cycle(config, tmp_path, start_hour=1, end_hour=2)
    assert json.loads(result.manifest_path.read_text())["status"] == "FAILED"


def test_symlinked_cycle_manifest_rejected(config, fake_stage, tmp_path):
    other = tmp_path / "other.json"
    other.write_text("{}")
    (tmp_path / "cycle_f001_f002.manifest.json").symlink_to(other)
    with pytest.raises(FileExistsError, match="symlink"):
        cycle.stage_native_bulk_cycle(config, tmp_path, start_hour=1, end_hour=2)
    assert other.read_text() == "{}"


def test_bad_lead_contract_is_never_accepted(config, fake_stage, tmp_path):
    cycle.stage_native_bulk_cycle(config, tmp_path, start_hour=1, end_hour=1)
    path = next(tmp_path.glob("*.nc.manifest.json"))
    body = json.loads(path.read_text())
    body["contract"].pop("scale_dtype")
    path.write_text(json.dumps(body))
    with pytest.raises(ValueError, match="missing/unknown scientific"):
        cycle.stage_native_bulk_cycle(config, tmp_path, start_hour=1, end_hour=1)


def test_no_paths_embedded_in_cycle_manifest(config, fake_stage, tmp_path):
    result = cycle.stage_native_bulk_cycle(config, tmp_path, start_hour=1, end_hour=2)
    payload = result.manifest_path.read_text()
    assert str(tmp_path) not in payload
    assert "https://" not in payload


def test_invalid_remote_scientific_version_rejected(config, fake_stage, tmp_path):
    _, mutators, _ = fake_stage
    mutators[1] = contract(1, nwm_version="v3.1")
    with pytest.raises(ValueError, match="invalid scientific identity"):
        cycle.stage_native_bulk_cycle(config, tmp_path, start_hour=1, end_hour=1)


def test_integration_uses_real_g4a_stage_and_local_reuse(config, tmp_path, monkeypatch):
    import io
    from streamflow_getter import nwm_bulk

    class Response(io.BytesIO):
        status = 200
        def __init__(self, body, hour):
            super().__init__(body)
            self.headers = {
                "Content-Length": str(len(body)),
                "x-goog-generation": f"generation-{hour}",
                "ETag": f'"etag-{hour}"',
            }
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.close()

    opened = []
    def open_fake(request, timeout):
        hour = int(request.full_url.rsplit(".f",1)[1][:3])
        opened.append(hour)
        return Response(f"native-f{hour:03d}".encode(), hour)

    monkeypatch.setattr(nwm_bulk, "urlopen", open_fake)
    monkeypatch.setattr(
        nwm_bulk, "_validate_native_source",
        lambda path, source: asdict(contract(source.lead_hour)),
    )
    first = cycle.stage_native_bulk_cycle(config, tmp_path, start_hour=1, end_hour=2)
    assert first.disposition == "published_cycle"
    assert opened == [1, 2]
    again = cycle.stage_native_bulk_cycle(config, tmp_path, start_hour=1, end_hour=2)
    assert again.disposition == "reused_verified_cycle"
    assert opened == [1, 2]
    assert [x.disposition for x in again.lead_receipts] == ["reused_local_only"] * 2
