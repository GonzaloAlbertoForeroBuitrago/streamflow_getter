"""Offline tests for one-hop topology and drainage-area exploration."""

import pandas as pd
import pytest

from streamflow_getter.geoglows.topology import GeoglowsTopology


def network():
    return GeoglowsTopology(
        pd.DataFrame(
            {
                "LINKNO": [100, 110, 200, 300, 500],
                "DSLINKNO": [200, 200, 300, -1, 300],
                "DSContArea": [50e6, 45e6, 70e6, 125e6, 35e6],
                "LengthGeodesicMeters": [300, 200, 500, 700, 120],
            }
        ),
        source="synthetic-test-network",
    )


def test_nearest_is_preserved_and_both_upstream_branches_are_returned():
    result = network().immediate_neighbors(200, usgs_area_km2=49)
    assert result.nearest_river_id == 200
    assert result.upstream_ids == (100, 110)
    assert result.downstream_ids == (300,)
    assert result.table["relation"].tolist() == [
        "nearest",
        "upstream",
        "upstream",
        "downstream",
    ]
    assert result.table["river_id"].tolist() == [200, 100, 110, 300]
    assert "Multiple immediate upstream" in " ".join(result.warnings)


def test_area_comparison_keeps_same_basis_and_units():
    result = network().immediate_neighbors(200, usgs_area_km2=49)
    rows = result.table.set_index("river_id")
    assert rows.at[200, "geoglows_area_km2"] == 70
    assert rows.at[100, "geoglows_area_km2"] == 50
    assert rows.at[100, "area_absolute_difference_km2"] == 1
    assert rows.at[100, "area_difference_pct_of_usgs"] == pytest.approx(100 / 49)
    # Area similarity must NOT replace the selected nearest reach.
    assert result.nearest_river_id == 200
    assert result.closest_area_river_id == 100


def test_one_hop_only_excludes_grandparents_and_other_tributaries():
    result = network().immediate_neighbors(100, usgs_area_km2=45)
    assert result.upstream_ids == ()
    assert result.downstream_ids == (200,)
    assert 300 not in set(result.table["river_id"])


def test_outlet_has_no_downstream_reach():
    result = network().immediate_neighbors(300, usgs_area_km2=110)
    assert result.downstream_ids == ()
    assert result.upstream_ids == (200, 500)
    assert any("outlet" in item for item in result.warnings)


def test_missing_downstream_is_not_silently_classified_as_outlet():
    frame = pd.DataFrame({"LINKNO": [200], "DSLINKNO": [999], "DSContArea": [1e6]})
    result = GeoglowsTopology(frame).immediate_neighbors(200)
    assert result.downstream_ids == ()
    assert any("not in the loaded metadata" in item for item in result.warnings)


def test_missing_usgs_area_does_not_create_fake_zeros():
    result = network().immediate_neighbors(200, usgs_area_km2=None)
    assert result.table["area_absolute_difference_km2"].isna().all()
    assert result.closest_area_river_id is None
    assert any("USGS drainage area unavailable" in item for item in result.warnings)


def test_missing_nearest_river_fails_explicitly():
    with pytest.raises(KeyError, match="not in the metadata"):
        network().immediate_neighbors(987654)


def test_duplicate_linkno_is_rejected():
    frame = pd.DataFrame(
        {"LINKNO": [200, 200], "DSLINKNO": [-1, -1], "DSContArea": [1e6, 2e6]}
    )
    with pytest.raises(ValueError, match="duplicate"):
        GeoglowsTopology(frame)


def test_missing_topology_is_rejected():
    with pytest.raises(ValueError, match="topology columns"):
        GeoglowsTopology(pd.DataFrame({"LINKNO": [1]}))


def test_fractional_river_id_is_rejected():
    frame = pd.DataFrame({"LINKNO": [100.5], "DSLINKNO": [-1], "DSContArea": [1e6]})
    with pytest.raises(ValueError, match="fractional IDs"):
        GeoglowsTopology(frame)


def test_invalid_area_is_not_misreported_as_a_zero_area():
    frame = pd.DataFrame({"LINKNO": [100], "DSLINKNO": [-1], "DSContArea": [-1]})
    result = GeoglowsTopology(frame).immediate_neighbors(100, usgs_area_km2=50)
    assert pd.isna(result.table.iloc[0]["geoglows_area_km2"])
    assert pd.isna(result.table.iloc[0]["area_difference_pct_of_usgs"])
