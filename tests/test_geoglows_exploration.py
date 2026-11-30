"""Offline contracts for one-hop GEOGLOWS exploration and discharge caching."""

from types import SimpleNamespace

import pandas as pd
import pytest

from streamflow_getter.geoglows.exploration import (
    GeoglowsNeighborSeries,
    choose_geoglows_neighbors,
    prepare_geoglows_exploration,
)
from streamflow_getter.geoglows.topology import GeoglowsTopology


def _network(*, missing_area=False):
    return GeoglowsTopology(
        pd.DataFrame(
            {
                "LINKNO": [110, 120, 200, 300, 400],
                "DSLINKNO": [200, 200, 300, -1, 110],
                "DSContArea": [
                    300e6,
                    None if missing_area else 520e6,
                    790e6,
                    810e6,
                    150e6,
                ],
                "LengthGeodesicMeters": [250, 300, 1500, 600, 200],
            }
        )
    )


def _explore(*, missing_area=False):
    neighbors = _network(missing_area=missing_area).immediate_neighbors(
        200, usgs_area_km2=745
    )
    return choose_geoglows_neighbors(neighbors)


def _samples():
    return pd.DataFrame(
        {
            "valid_time": pd.to_datetime(
                ["2025-07-04T03:00:00Z", "2025-07-04T04:00:00Z"], utc=True
            ),
            "streamflow_m3s": [0.0, 2.5],
        }
    )


def test_largest_incoming_area_is_compact_view_only():
    selected = _explore()
    assert selected.nearest_river_id == 200
    assert selected.principal_upstream_id == 120
    assert selected.other_upstream_ids == (110,)
    assert selected.downstream_id == 300
    assert selected.roles == {
        200: "nearest",
        120: "upstream",
        300: "downstream",
        110: "other",
    }
    assert selected.primary_table["river_id"].tolist() == [200, 120, 300]
    assert set(selected.full_table["river_id"]) == {110, 120, 200, 300}
    assert selected.neighbors.closest_area_river_id == 200


def test_missing_upstream_area_prevents_arbitrary_branch_choice():
    selected = _explore(missing_area=True)
    assert selected.principal_upstream_id is None
    assert selected.other_upstream_ids == (110, 120)
    assert set(selected.primary_table["river_id"]) == {200, 300}


def test_no_geoglows_id_omits_optional_network(monkeypatch):
    compare = SimpleNamespace(ids={"geoglows": None}, metadata={})

    def forbidden(*_args, **_kwargs):
        raise AssertionError("No topology lookup expected")

    monkeypatch.setattr(GeoglowsTopology, "from_parquet", forbidden)
    assert prepare_geoglows_exploration(compare, "absent.parquet") is None


def test_prepare_reads_existing_usgs_area(monkeypatch):
    network = _network()
    monkeypatch.setattr(GeoglowsTopology, "from_parquet", lambda _: network)
    compare = SimpleNamespace(
        ids={"geoglows": 200},
        metadata={"drainage_area_comparison": {"reference_area_km2": 745.0}},
    )
    selection = prepare_geoglows_exploration(compare, "topology.parquet")
    assert selection is not None
    assert selection.full_table.iloc[0]["usgs_area_km2"] == 745.0


def test_series_fetch_on_demand_reuse_and_nearest_no_request():
    calls = []

    def fake_fetch(river, start, end):
        calls.append((river, start, end))
        return _samples()

    series = GeoglowsNeighborSeries(
        _explore(),
        start="2025-07-04T03:00Z",
        end="2025-07-04T12:00Z",
        fetcher=fake_fetch,
    )
    assert series.get(200) is None
    first = series.get(120)
    assert first["streamflow_m3s"].iloc[0] == 0.0
    first.loc[0, "streamflow_m3s"] = 999.0
    assert series.get(120)["streamflow_m3s"].iloc[0] == 0.0
    assert series.cached_ids == (120,)
    assert len(calls) == 1


def test_failed_fetch_not_cached_and_retry_is_possible():
    calls = []

    def flaky(*_args):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("simulated transient remote issue")
        return _samples()

    series = GeoglowsNeighborSeries(_explore(), start="a", end="b", fetcher=flaky)
    with pytest.raises(OSError, match="transient"):
        series.get(120)
    assert series.cached_ids == ()
    assert len(series.get(120)) == 2
    assert len(calls) == 2


def test_nonfinite_values_are_rejected_without_caching():
    def bad(*_args):
        frame = _samples()
        frame.loc[0, "streamflow_m3s"] = float("inf")
        return frame

    series = GeoglowsNeighborSeries(_explore(), start="a", end="b", fetcher=bad)
    with pytest.raises(ValueError, match="non-finite"):
        series.get(120)
    assert series.cached_ids == ()


def test_unknown_river_is_never_fetched():
    series = GeoglowsNeighborSeries(
        _explore(), start="a", end="b", fetcher=lambda *_: _samples()
    )
    with pytest.raises(ValueError, match="not an immediate selected neighbor"):
        series.get(999)
