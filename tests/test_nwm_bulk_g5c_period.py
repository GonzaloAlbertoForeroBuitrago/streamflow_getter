"""G5c offline contracts. Network I/O is forbidden; synthetic stores are tiny.

Run with: uv run --locked --extra operational pytest -q tests/test_nwm_bulk_g5c_period.py
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from streamflow_getter import nwm_bulk_period as p


class FakeStore:
    def __init__(self, folder, *, date="2026-04-19", cycle=0, version="3.0", network="a" * 64):
        self.path = folder
        self.feature_count = 3
        self.lead_hours = (1, 2)
        ref = datetime.fromisoformat(date).replace(hour=cycle, tzinfo=timezone.utc)
        self.forecast_init_utc = ref.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.valid_times_utc = tuple((ref + timedelta(hours=lead)).strftime("%Y-%m-%dT%H:%M:%SZ") for lead in self.lead_hours)
        self.manifest = {
            "simulation": {"date": date, "cycle": cycle, "product": "short_range", "domain": "conus", "expected_nwm_version": version},
            "network": {"nwm_version": "v" + version},
            "matrix_sha256": "b" * 64, "source_cycle_sha256": "c" * 64, "ordered_feature_sha256": network,
        }
        self.calls = []

    def get_window(self, feature_ids, start_utc, end_utc, *, raw=False):
        features = tuple(feature_ids)
        self.calls.append((features, start_utc, end_utc, raw))
        times = tuple(t for t in self.valid_times_utc if start_utc <= p._utc(t) < end_utc)
        return SimpleNamespace(feature_ids=features, valid_times_utc=times,
                               values=np.arange(len(features) * len(times)).reshape(len(features), len(times)))


@pytest.fixture
def fake_stores(tmp_path, monkeypatch):
    store_map = {}
    def make(name, **kwargs):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "manifest.json").write_text(json.dumps({"fake": name}))
        store_map[folder] = FakeStore(folder, **kwargs)
        return folder
    def open_store(path, *, verify_full_matrix):
        return store_map[Path(path)]
    monkeypatch.setattr(p, "_open_store", open_store)
    return make, store_map


def test_plan_reuses_existing_request_planner():
    result = p.plan_bulk_period("2026-04-19", "2026-04-20", cycles=(0, 12), max_cycles=4)
    assert len(result.cycles) == 4
    assert [r.identity for r in result.cycles] == [
        "2026-04-19/t00z/short_range/conus", "2026-04-19/t12z/short_range/conus",
        "2026-04-20/t00z/short_range/conus", "2026-04-20/t12z/short_range/conus",
    ]
    assert all(len(r.lead_hours) == 18 and r.version == "3.0" for r in result.cycles)


def test_plan_supports_small_lead_window():
    result = p.plan_bulk_period("2026-04-19", "2026-04-19", start_hour=2, end_hour=3)
    assert result.cycles[0].lead_hours == (2, 3)


@pytest.mark.parametrize("start,end,cycles,max_cycles", [
    ("2026-04-20", "2026-04-19", (0,), 7),
    ("2026-04-19", "2026-04-22", (0, 12), 7),
    ("2026-04-19", "2026-04-19", (), 7),
    ("2026-04-19", "2026-04-19", (0,), 0),
    ("2026-04-19", "2026-04-19", (0,), 33),
    ("2026-04-19", "2026-04-19", (0, 0), 7),
    ("2026-04-19", "2026-04-19", (30,), 7),
    ("2026-04-19", "2026-04-19", (0,), True),
    ("2026/04/19", "2026-04-19", (0,), 7),
])
def test_plan_rejects_invalid_request(start, end, cycles, max_cycles):
    with pytest.raises((TypeError, ValueError)):
        p.plan_bulk_period(start, end, cycles=cycles, max_cycles=max_cycles)


@pytest.mark.parametrize("bad", ["medium_range_mem1", "analysis_assim", "foo"])
def test_plan_rejects_unsupported_products(bad):
    with pytest.raises(ValueError, match="short_range"):
        p.plan_bulk_period("2026-04-19", "2026-04-19", product=bad)


def test_plan_rejects_noncontiguous_or_wrong_leads():
    with pytest.raises(ValueError):
        p.plan_bulk_period("2026-04-19", "2026-04-19", start_hour=2, end_hour=25)
    with pytest.raises(ValueError):
        p.plan_bulk_period("2026-04-19", "2026-04-19", start_hour=True, end_hour=1)


def test_plan_refuses_unknown_nwm_version():
    with pytest.raises(ValueError, match="unknown"):
        p.plan_bulk_period("2017-12-31", "2017-12-31")


def test_catalog_published_and_reused(fake_stores, tmp_path):
    make, _ = fake_stores
    a = make("storeA")
    b = make("storeB", date="2026-04-20")
    path = tmp_path / "catalogs" / "period.json"
    receipt = p.publish_verified_period_catalog([b, a], path)
    assert receipt.disposition == "published_catalog"
    assert receipt.cycle_count == 2
    assert receipt.identities[0] == "2026-04-19/t00z/short_range/conus"
    assert receipt.identities[1] == "2026-04-20/t00z/short_range/conus"
    assert json.loads(path.read_text())["status"] == "VERIFIED"
    again = p.publish_verified_period_catalog([a, b], path)
    assert again.disposition == "reused_verified_catalog"
    assert not list(path.parent.glob("*.part"))


def test_catalog_rejects_duplicate_cycles(fake_stores, tmp_path):
    make, _ = fake_stores
    with pytest.raises(ValueError, match="Duplicate"):
        p.publish_verified_period_catalog([make("one"), make("two")], tmp_path / "duplicate.json")


def test_catalog_refuses_different_contents_no_overwrite(fake_stores, tmp_path):
    make, _ = fake_stores
    a = make("one")
    b = make("two", date="2026-04-20")
    target = tmp_path / "archive.json"
    p.publish_verified_period_catalog([a], target)
    before = target.read_bytes()
    with pytest.raises(FileExistsError, match="differs"):
        p.publish_verified_period_catalog([a, b], target)
    assert target.read_bytes() == before


def test_catalog_rejects_missing_or_symlink_store(fake_stores, tmp_path):
    make, _ = fake_stores
    with pytest.raises(ValueError, match="non-symlink"):
        p.publish_verified_period_catalog([tmp_path / "missing"], tmp_path / "x.json")
    path = make("source")
    link = tmp_path / "alias"
    link.symlink_to(path)
    with pytest.raises(ValueError, match="non-symlink"):
        p.publish_verified_period_catalog([link], tmp_path / "x.json")


def test_catalog_does_not_publish_on_bad_store(fake_stores, tmp_path):
    make, stores = fake_stores
    a = make("one")
    b = make("two", date="2026-04-20")
    stores[b].manifest["network"]["nwm_version"] = "v3.1"
    path = tmp_path / "out.json"
    with pytest.raises(ValueError, match="do not agree"):
        p.publish_verified_period_catalog([a, b], path)
    assert not path.exists()


def test_catalog_open_rechecks_manifest_content(fake_stores, tmp_path):
    make, _ = fake_stores
    a = make("one")
    target = tmp_path / "catalog.json"
    p.publish_verified_period_catalog([a], target)
    catalog = p.open_verified_period_catalog(target)
    assert len(catalog.cycles) == 1
    (a / "manifest.json").write_text("{}")
    with pytest.raises(ValueError, match="changed"):
        p.open_verified_period_catalog(target)


def test_catalog_open_rejects_corrupted_catalog(fake_stores, tmp_path):
    make, _ = fake_stores
    p.publish_verified_period_catalog([make("one")], tmp_path / "catalog.json")
    path = tmp_path / "catalog.json"
    record = json.loads(path.read_text())
    record["cycles"].append(record["cycles"][0])
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="Duplicate"):
        p.open_verified_period_catalog(path)


def test_catalog_keeps_two_init_same_valid_time_separate(fake_stores, tmp_path):
    make, _ = fake_stores
    one = make("cycle0", cycle=0)
    two = make("cycle1", cycle=1)
    target = tmp_path / "period.json"
    p.publish_verified_period_catalog([two, one], target)
    period = p.open_verified_period_catalog(target)
    assert len(period.cycles) == 2
    results = period.get_reaches((101, 179), "2026-04-19T02:00:00Z", "2026-04-19T03:00:00Z", raw=True)
    assert len(results) == 2
    assert [r.cycle_identity for r in results] == [
        "2026-04-19/t00z/short_range/conus", "2026-04-19/t01z/short_range/conus",
    ]
    assert results[0].result.valid_times_utc == ("2026-04-19T02:00:00Z",)
    assert results[1].result.valid_times_utc == ("2026-04-19T02:00:00Z",)
    assert results[0].forecast_init_utc != results[1].forecast_init_utc


def test_generator_reach_ids_repeated_across_cycles(fake_stores, tmp_path):
    make, stores = fake_stores
    a = make("one", cycle=0)
    b = make("two", cycle=1)
    target = tmp_path / "c.json"
    p.publish_verified_period_catalog([a, b], target)
    period = p.open_verified_period_catalog(target)
    results = period.get_reaches((x for x in [101, 179]), "2026-04-19T02:00:00Z", "2026-04-19T03:00:00Z")
    assert len(results) == 2
    assert stores[a].calls[0][0] == (101, 179)
    assert stores[b].calls[0][0] == (101, 179)


def test_mixed_network_requires_explicit_optin(fake_stores, tmp_path):
    make, _ = fake_stores
    a = make("one", cycle=0)
    b = make("two", cycle=1, version="3.1", network="f"*64)
    target = tmp_path / "c.json"
    p.publish_verified_period_catalog([a, b], target)
    period = p.open_verified_period_catalog(target)
    with pytest.raises(ValueError, match="Mixed NWM"):
        period.get_reaches([101], "2026-04-19T02:00:00Z", "2026-04-19T03:00:00Z")
    results = period.get_reaches([101], "2026-04-19T02:00:00Z", "2026-04-19T03:00:00Z", allow_mixed_networks=True)
    assert len(results) == 2
    assert results[0].ordered_feature_sha256 != results[1].ordered_feature_sha256


def test_select_cycle_does_not_mix_runs(fake_stores, tmp_path):
    make, _ = fake_stores
    a = make("a", cycle=0)
    b = make("b", cycle=1)
    target = tmp_path / "c.json"
    p.publish_verified_period_catalog([a, b], target)
    period = p.open_verified_period_catalog(target)
    expected = "2026-04-19/t01z/short_range/conus"
    assert period.get_store(expected) is not None
    result = period.get_reaches([101], "2026-04-19T02:00:00Z", "2026-04-19T03:00:00Z", cycle_identities=[expected])
    assert len(result) == 1 and result[0].cycle_identity == expected
    with pytest.raises(ValueError, match="Unknown"):
        period.get_store("unknown")


@pytest.mark.parametrize("start,end", [
    ("2026-04-19T03:00:00Z", "2026-04-19T02:00:00Z"),
    ("2026-04-19T02:00:00", "2026-04-19T04:00:00Z"),
])
def test_window_rejects_invalid_times(fake_stores, tmp_path, start, end):
    make, _ = fake_stores
    a = make("one")
    path = tmp_path / "c.json"
    p.publish_verified_period_catalog([a], path)
    with pytest.raises(ValueError):
        p.open_verified_period_catalog(path).get_reaches([101], start, end)


def test_window_empty_interval_fails(fake_stores, tmp_path):
    make, _ = fake_stores
    a = make("one")
    path = tmp_path / "c.json"
    p.publish_verified_period_catalog([a], path)
    with pytest.raises(ValueError, match="No valid times"):
        p.open_verified_period_catalog(path).get_reaches([101], "2026-05-01T00:00:00Z", "2026-05-02T00:00:00Z")


def test_run_period_network_disabled_preflights_all(tmp_path, monkeypatch):
    plan = p.plan_bulk_period("2026-04-19", "2026-04-20")
    stage_calls = []
    def stage(*args, **kwargs):
        stage_calls.append(1)
        raise AssertionError("Unexpected network staging")
    monkeypatch.setattr("streamflow_getter.nwm_bulk_cycle.stage_native_bulk_cycle", stage)
    with pytest.raises(FileNotFoundError, match="network disabled"):
        p.run_bulk_period(plan, tmp_path)
    assert stage_calls == []
    assert not (tmp_path / "data").exists()


def synthetic_store_record(path, *, verify_full_matrix):
    path = Path(path)
    return {
        "identity": f"{path.parts[-3]}/{path.parts[-2]}/{path.parts[-4]}/{path.parts[-5]}",
        "nwm_version": "v3.0",
        "lead_hours": [1, 2] if "test_run_period_reuses" in str(path) else [1],
        "forecast_init_utc": f"{path.parts[-3]}T{path.parts[-2][1:3]}:00:00Z",
    }


def test_run_period_reuses_native_manifests_when_network_disabled(tmp_path, monkeypatch):
    plan = p.plan_bulk_period("2026-04-19", "2026-04-20", start_hour=1, end_hour=2)
    for row in plan.cycles:
        manifest = tmp_path / "data/nwm_bulk/native/period_v1" / row.domain / row.product / row.date / f"t{row.cycle:02d}z" / "cycle_f001_f002.manifest.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("{}")
    ingested = []
    monkeypatch.setattr(p, "_store_record", synthetic_store_record)
    def ingest(source, target, **kwargs):
        ingested.append((source, target))
        return SimpleNamespace(path=target)
    monkeypatch.setattr("streamflow_getter.nwm_bulk_store.ingest_verified_native_cycle", ingest)
    result = SimpleNamespace(disposition="published_catalog")
    monkeypatch.setattr(p, "publish_verified_period_catalog", lambda paths, target: result)
    assert p.run_bulk_period(plan, tmp_path) is result
    assert len(ingested) == 2
    assert ingested[0][1] != ingested[1][1]


def test_run_period_partial_failure_no_catalog(tmp_path, monkeypatch):
    plan = p.plan_bulk_period("2026-04-19", "2026-04-20", start_hour=1, end_hour=1)
    calls = []
    def stage(config, target, **kwargs):
        calls.append(config.date)
        if len(calls) == 2:
            raise RuntimeError("remote source unavailable")
        return SimpleNamespace(manifest_path=target / "cycle_f001_f001.manifest.json")
    monkeypatch.setattr("streamflow_getter.nwm_bulk_cycle.stage_native_bulk_cycle", stage)
    monkeypatch.setattr("streamflow_getter.nwm_bulk_store.ingest_verified_native_cycle", lambda source, path, **kw: SimpleNamespace(path=path))
    monkeypatch.setattr(p, "_store_record", synthetic_store_record)
    monkeypatch.setattr(p, "publish_verified_period_catalog", lambda *args, **kwargs: pytest.fail("Published incomplete catalog"))
    with pytest.raises(RuntimeError, match="remote source unavailable"):
        p.run_bulk_period(plan, tmp_path, download_missing=True)
    assert len(calls) == 2


def test_run_period_rejects_forged_identity_before_writes(tmp_path):
    plan = p.plan_bulk_period("2026-04-19", "2026-04-19")
    bad = p.BulkPeriodPlan((p.PeriodCyclePlan(**{**plan.cycles[0].__dict__, "identity": "../../escape"}),), plan.start_date, plan.end_date)
    with pytest.raises(ValueError, match="Malformed"):
        p.run_bulk_period(bad, tmp_path)
    assert not (tmp_path / "data").exists()
