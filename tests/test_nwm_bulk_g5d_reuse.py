"""G5d offline tests: reuse verified G4c stores without repeating HTTP downloads.

These use stubs only for upstream source/network I/O. G5d validation logic,
identity checks, manifest preflight, and work sequencing are the real module.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from streamflow_getter import nwm_bulk_period as period


def make_plan(*, dates=("2026-04-19",), cycles=(0, 12), leads=(1, 2, 3)):
    items = []
    for day in dates:
        for cycle in cycles:
            items.append(period.PeriodCyclePlan(
                date=day, cycle=cycle, product="short_range", domain="conus",
                version="3.0", lead_hours=leads,
                identity=f"{day}/t{cycle:02d}z/short_range/conus",
                forecast_init_utc=f"{day}T{cycle:02d}:00:00Z",
            ))
    return period.BulkPeriodPlan(tuple(items), dates[0], dates[-1])


@pytest.fixture
def fake_io(tmp_path, monkeypatch):
    calls = {"stage": [], "ingest": [], "catalog": [], "hashes": []}
    records = {}

    class ForecastConfig:
        def __init__(self, date, cycle, product, domain):
            self.date, self.cycle, self.product, self.domain = date, cycle, product, domain

        def forecast_hours(self, start, end):
            return list(range(start, end + 1))

    def resolver(_):
        return "3.0"

    def row_for(item):
        return {
            "identity": item.identity,
            "nwm_version": "v" + item.version,
            "lead_hours": list(item.lead_hours),
            "forecast_init_utc": item.forecast_init_utc,
        }

    def add_store(path, item):
        path = Path(path).absolute()
        path.mkdir(parents=True, exist_ok=True)
        records[path] = row_for(item)
        return path

    def check_store(path, *, verify_full_matrix):
        path = Path(path).absolute()
        calls["hashes"].append((path, verify_full_matrix))
        return dict(records[path])

    def stage(config, destination_dir, *, start_hour, end_hour, timeout_seconds):
        calls["stage"].append((config.date, config.cycle, start_hour, end_hour))
        native = Path(destination_dir)
        native.mkdir(parents=True, exist_ok=True)
        manifest = native / f"cycle_f{start_hour:03d}_f{end_hour:03d}.manifest.json"
        manifest.write_text("{}")
        return SimpleNamespace(manifest_path=manifest)

    def ingest(cycle_manifest, store_path, *, chunk_rows, block_rows, hdf5_cache_mib):
        calls["ingest"].append((Path(cycle_manifest), Path(store_path)))
        folder = Path(store_path).absolute()
        if folder not in records:
            raise AssertionError("Store fixture missing: " + str(folder))
        folder.mkdir(parents=True, exist_ok=True)
        return SimpleNamespace(path=folder)

    def publish(paths, target):
        calls["catalog"].append((tuple(map(Path, paths)), Path(target)))
        return period.PeriodCatalogReceipt(
            Path(target), "published_catalog", len(paths),
            tuple(records[Path(p).absolute()]["identity"] for p in paths)
        )

    monkeypatch.setattr(period, "_store_record", check_store)
    monkeypatch.setattr(period, "publish_verified_period_catalog", publish)
    monkeypatch.setitem(sys.modules, "streamflow_getter.nwm_bulk_cycle", SimpleNamespace(stage_native_bulk_cycle=stage))
    monkeypatch.setitem(sys.modules, "streamflow_getter.nwm_bulk_store", SimpleNamespace(ingest_verified_native_cycle=ingest))
    monkeypatch.setitem(sys.modules, "streamflow_getter.operational_nwm", SimpleNamespace(ForecastConfig=ForecastConfig))
    monkeypatch.setitem(sys.modules, "streamflow_getter.operational_versions", SimpleNamespace(resolve_operational_nwm_version=resolver))
    return tmp_path, calls, records, add_store


def test_reuses_existing_stores_without_network_or_ingestion(fake_io):
    root, calls, _, add_store = fake_io
    plan = make_plan()
    first, second = plan.cycles
    a = add_store(root / "previous_A", first)
    b = add_store(root / "previous_B", second)
    result = period.run_bulk_period(plan, root, existing_store_paths={first.identity: a, second.identity: b})
    assert result.cycle_count == 2
    assert calls["stage"] == calls["ingest"] == []
    assert calls["catalog"][0][0] == (a, b)
    assert all(verify for _, verify in calls["hashes"])


def test_automatic_reuse_of_period_v1_store_without_native_manifest(fake_io):
    root, calls, _, add_store = fake_io
    plan = make_plan(cycles=(0,))
    item = plan.cycles[0]
    path = root / "data/nwm_bulk/stores/period_v1/conus/short_range/2026-04-19/t00z/zarr-zstd"
    add_store(path, item)
    result = period.run_bulk_period(plan, root)
    assert result.cycle_count == 1
    assert not calls["stage"] and not calls["ingest"]
    assert calls["catalog"][0][0] == (path,)


@pytest.mark.parametrize("field,new_value", [
    ("identity", "2026-04-19/t03z/short_range/conus"),
    ("nwm_version", "v3.1"),
    ("lead_hours", [1, 2]),
    ("forecast_init_utc", "2026-04-19T12:00:00Z"),
])
def test_rejects_incompatible_existing_store_before_side_effects(fake_io, field, new_value):
    root, calls, records, add_store = fake_io
    plan = make_plan(cycles=(0,))
    item = plan.cycles[0]
    path = add_store(root / "provided", item)
    records[path][field] = new_value
    with pytest.raises(ValueError, match="does not match"):
        period.run_bulk_period(plan, root, existing_store_paths={item.identity: path}, download_missing=True)
    assert calls["stage"] == calls["ingest"] == calls["catalog"] == []


def test_rejects_unrequested_identity_before_side_effects(fake_io):
    root, calls, _, add_store = fake_io
    plan = make_plan(cycles=(0,))
    path = add_store(root / "provided", plan.cycles[0])
    with pytest.raises(ValueError, match="unrequested"):
        period.run_bulk_period(plan, root, existing_store_paths={"wrong": path}, download_missing=True)
    assert not calls["stage"] and not calls["ingest"]


@pytest.mark.parametrize("bad", [[], 1, {"x": 123}, {12: "path"}])
def test_invalid_existing_store_map_rejected(fake_io, bad):
    root, calls, _, _ = fake_io
    with pytest.raises((TypeError, ValueError)):
        period.run_bulk_period(make_plan(cycles=(0,)), root, existing_store_paths=bad)
    assert not calls["stage"]


def test_no_network_preflight_blocks_unavailable_cycle_without_partial_write(fake_io):
    root, calls, _, add_store = fake_io
    plan = make_plan()
    a = add_store(root / "cycle_A", plan.cycles[0])
    with pytest.raises(FileNotFoundError, match="network disabled"):
        period.run_bulk_period(plan, root, existing_store_paths={plan.cycles[0].identity: a})
    assert calls["stage"] == calls["ingest"] == calls["catalog"] == []


def test_with_explicit_download_opt_in_stages_only_missing_cycle(fake_io):
    root, calls, records, add_store = fake_io
    plan = make_plan()
    a = add_store(root / "cycle_A", plan.cycles[0])
    b = root / "data/nwm_bulk/stores/period_v1/conus/short_range/2026-04-19/t12z/zarr-zstd"
    # A just-generated store will be validated through its own G4c ingest.
    records[b.absolute()] = {
        "identity": plan.cycles[1].identity, "nwm_version": "v3.0",
        "lead_hours": [1, 2, 3], "forecast_init_utc": plan.cycles[1].forecast_init_utc,
    }
    result = period.run_bulk_period(plan, root, existing_store_paths={plan.cycles[0].identity: a}, download_missing=True)
    assert result.cycle_count == 2
    assert calls["stage"] == [("2026-04-19", 12, 1, 3)]
    assert len(calls["ingest"]) == 1
    assert calls["catalog"][0][0] == (a, b)


def test_refuses_symlinked_existing_store(fake_io):
    root, calls, _, add_store = fake_io
    plan = make_plan(cycles=(0,))
    a = add_store(root / "real", plan.cycles[0])
    link = root / "linked"
    link.symlink_to(a, target_is_directory=True)
    with pytest.raises(ValueError, match="symlinked"):
        period.run_bulk_period(plan, root, existing_store_paths={plan.cycles[0].identity: link})
    assert not calls["stage"]
