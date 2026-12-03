"""G5b strict crosswalk and mapping contract; entirely offline, no NetCDF download."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import numpy as np
import pytest

from streamflow_getter.nwm_bulk_gages import (
    VerifiedNWMGageStore, open_verified_nwm_gage_store, _requested_gages,
)


@dataclass
class FakeStore:
    manifest: dict

    def get_reaches(self, features, *, lead_hours=None, raw=False):
        if any(v not in {101, 179, 181} for v in features):
            raise ValueError("Unknown feature IDs")
        leads = (1, 2) if lead_hours is None else tuple(lead_hours)
        vals = np.asarray([[{101:38, 179:0, 181:-999900}[v]] * len(leads)
                           for v in features], dtype=np.int32)
        if not raw:
            vals = vals.astype("float64") * np.float64(np.float32(.01))
            vals[vals == -999900 * np.float64(np.float32(.01))] = np.nan
        return SimpleNamespace(feature_ids=tuple(features), lead_hours=leads,
                               valid_times_utc=tuple(f"2026-04-19T{h:02d}:00:00Z" for h in leads),
                               values=vals, raw=raw, units="encoded int32" if raw else "m3 s-1",
                               missing_value=-999900)

    def get_window(self, features, start, end, *, raw=False):
        if start == end:
            raise ValueError("Window end must be after start")
        return self.get_reaches(features, lead_hours=(2,), raw=raw)


@pytest.fixture
def env(monkeypatch):
    index = {"01234567": 101, "98765432": 179, "7654321": 181}
    digest = "a" * 64
    provenance = {"crosswalk_sha256": digest, "network_version": "3.0", "gage_count": len(index)}
    rr = ModuleType("streamflow_getter.reach_resolution")
    rr.classify_gage_index_version = lambda mapping: {
        "crosswalk_sha256": digest, "network_version": "3.0", "gage_count": len(mapping)}
    rr.validate_routelink_compatibility = lambda vers, actual: (
        "compatible" if actual == vers[0] else (_ for _ in ()).throw(ValueError("incompatible")))
    def resolve_gages(gages, mapping):
        result = {}
        for gage in gages:
            if gage not in mapping:
                raise ValueError(f"Gage not found in RouteLink: {gage}")
            result[gage] = mapping[gage]
        return result
    rr.resolve_gages = resolve_gages
    rr.load_gage_index_with_provenance = lambda path, engine=None: (index.copy(), provenance.copy())
    monkeypatch.setitem(sys.modules, "streamflow_getter.reach_resolution", rr)
    import streamflow_getter
    monkeypatch.setattr(streamflow_getter, "reach_resolution", rr, raising=False)
    store = FakeStore({"network": {"nwm_version": "v3.0"},
                       "simulation": {"expected_nwm_version": "3.0"},
                       "ordered_feature_sha256": "b" * 64})
    return store, index, provenance, rr


def test_version_and_provenance_valid(env):
    store, index, provenance, _ = env
    wrapper = VerifiedNWMGageStore(store, index, provenance)
    assert wrapper.routelink_version == "3.0"
    assert wrapper.gage_count == 3
    assert wrapper.crosswalk_sha256 == "a" * 64


def test_exact_order_and_leads_raw(env):
    store, index, provenance, _ = env
    query = VerifiedNWMGageStore(store, index, provenance)
    result = query.get_gages(["98765432", "01234567"], lead_hours=[2, 1], raw=True)
    assert result.gage_ids == ("98765432", "01234567")
    assert result.feature_ids == (179, 101)
    assert result.lead_hours == (2, 1)
    np.testing.assert_array_equal(result.values, [[0, 0], [38, 38]])
    assert result.crosswalk_sha256 == "a" * 64


def test_decoded_missing_and_valid_zero(env):
    store, index, provenance, _ = env
    q = VerifiedNWMGageStore(store, index, provenance)
    result = q.get_gages(["7654321", "98765432", "01234567"])
    assert np.isnan(result.values[0]).all()
    assert (result.values[1] == 0).all()
    assert result.values[2, 0] == np.float64(38) * np.float64(np.float32(.01))


def test_window_delegation(env):
    store, index, provenance, _ = env
    wrapper = VerifiedNWMGageStore(store, index, provenance)
    q = wrapper.get_gage_window(["01234567"], "2026-04-19T02:00:00Z", "2026-04-19T03:00:00Z")
    assert q.lead_hours == (2,)
    assert q.valid_times_utc == ("2026-04-19T02:00:00Z",)


@pytest.mark.parametrize("gages", [[], None, [1234567], [""], ["   "], [" 01234567"],
                                  ["01234567 "], ["01234567", "01234567"], "01234567", b"01234567"])
def test_bad_gage_inputs(env, gages):
    store, index, provenance, _ = env
    wrapper = VerifiedNWMGageStore(store, index, provenance)
    with pytest.raises(ValueError, match="gage_ids|Duplicate"):
        wrapper.get_gages(gages)


def test_unknown_gage_not_padded(env):
    store, index, provenance, _ = env
    wrapper = VerifiedNWMGageStore(store, index, provenance)
    with pytest.raises(ValueError, match="not found"):
        wrapper.get_gages(["1234567"])


def test_unmapped_feature_rejected_by_store(env):
    store, index, provenance, _ = env
    index["32112345"] = 999999
    wrapper = VerifiedNWMGageStore(store, index, {**provenance, "gage_count": 4})
    with pytest.raises(ValueError, match="Unknown feature"):
        wrapper.get_gages(["32112345"])


def test_unknown_version_rejected(env, monkeypatch):
    store, index, provenance, rr = env
    monkeypatch.setattr(rr, "classify_gage_index_version", lambda _: {**provenance, "network_version": None})
    with pytest.raises(ValueError, match="provenance"):
        VerifiedNWMGageStore(store, index, provenance)
    unknown = {**provenance, "network_version": None}
    with pytest.raises(ValueError, match="Unclassified"):
        VerifiedNWMGageStore(store, index, unknown)


def test_wrong_version_rejected(env, monkeypatch):
    store, index, provenance, rr = env
    monkeypatch.setattr(rr, "classify_gage_index_version", lambda _: {**provenance, "network_version": "3.1"})
    with pytest.raises(ValueError, match="provenance"):
        VerifiedNWMGageStore(store, index, provenance)
    with pytest.raises(ValueError, match="incompatible"):
        VerifiedNWMGageStore(store, index, {**provenance, "network_version": "3.1"})


def test_forged_hash_rejected(env):
    store, index, provenance, _ = env
    with pytest.raises(ValueError, match="provenance"):
        VerifiedNWMGageStore(store, index, {**provenance, "crosswalk_sha256": "f" * 64})


def test_wrong_gage_count_rejected(env):
    store, index, provenance, _ = env
    with pytest.raises(ValueError, match="provenance"):
        VerifiedNWMGageStore(store, index, {**provenance, "gage_count": 6})


@pytest.mark.parametrize("network,simulation", [
    ({"nwm_version": "v3.1"}, {"expected_nwm_version": "3.0"}),
    ({"nwm_version": "anything"}, {"expected_nwm_version": "3.0"}),
    ({"nwm_version": "v3.0"}, {"expected_nwm_version": "3.1"}),
    (None, {}),
])
def test_bad_store_version(env, network, simulation):
    store, index, provenance, _ = env
    store.manifest["network"] = network
    store.manifest["simulation"] = simulation
    with pytest.raises(ValueError, match="store|version|network"):
        VerifiedNWMGageStore(store, index, provenance)


def test_duplicate_resolved_features_rejected(env, monkeypatch):
    store, index, provenance, rr = env
    index["98765432"] = 101
    wrapper = VerifiedNWMGageStore(store, index, provenance)
    with pytest.raises(ValueError, match="Ambiguous"):
        wrapper.get_gages(["01234567", "98765432"])


def test_bad_feature_id_rejected(env):
    store, index, provenance, rr = env
    index["98765432"] = True
    wrapper = VerifiedNWMGageStore(store, index, provenance)
    with pytest.raises(ValueError, match="invalid feature"):
        wrapper.get_gages(["98765432"])


def test_loader_requires_existing_file(env, tmp_path):
    with pytest.raises(ValueError, match="RouteLink"):
        open_verified_nwm_gage_store(tmp_path / "store", tmp_path / "missing.nc")


def test_loader_rejects_symlink(env, tmp_path):
    src = tmp_path / "route.nc"
    src.write_bytes(b"fake")
    link = tmp_path / "link.nc"
    link.symlink_to(src)
    with pytest.raises(ValueError, match="non-symlink"):
        open_verified_nwm_gage_store(tmp_path / "store", link)


def test_loader_uses_live_g5_reader(env, tmp_path, monkeypatch):
    store, index, provenance, rr = env
    route = tmp_path / "route.nc"
    route.write_bytes(b"placeholder")
    g5 = ModuleType("streamflow_getter.nwm_bulk_query")
    opened = []
    def open_store(path, *, verify_full_matrix=False):
        opened.append((path, verify_full_matrix))
        return store
    g5.open_verified_nwm_store = open_store
    monkeypatch.setitem(sys.modules, "streamflow_getter.nwm_bulk_query", g5)
    wrapper = open_verified_nwm_gage_store(tmp_path / "store", route, verify_full_matrix=True)
    assert opened == [(tmp_path / "store", True)]
    assert wrapper.get_gages(["01234567"], raw=True).feature_ids == (101,)


def test_list_gages_exact_order_and_limit(env):
    store, index, provenance, _ = env
    wrapper = VerifiedNWMGageStore(store, index, provenance)
    assert wrapper.list_gages(limit=2) == ("01234567", "7654321")
    assert wrapper.list_gages(limit=None) == tuple(sorted(index))
    for bad in (0, -1, True, 3.5):
        with pytest.raises(ValueError, match="limit"):
            wrapper.list_gages(limit=bad)


def test_unexpected_returned_reach_identity_rejected(env, monkeypatch):
    store, index, provenance, _ = env
    query = VerifiedNWMGageStore(store, index, provenance)
    def mismatched(features, *, lead_hours=None, raw=False):
        return SimpleNamespace(feature_ids=(999,), lead_hours=(1,),
                               valid_times_utc=("2026-04-19T01:00:00Z",),
                               values=np.asarray([[0]], dtype="int32"),
                               raw=True, units="encoded int32", missing_value=-999900)
    monkeypatch.setattr(store, "get_reaches", mismatched)
    with pytest.raises(ValueError, match="does not match"):
        query.get_gages(["01234567"], raw=True)
