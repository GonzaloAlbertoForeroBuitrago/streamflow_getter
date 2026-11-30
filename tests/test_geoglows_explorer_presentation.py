"""Non-network presentation regression tests for the optional GEOGLOWS view."""

from types import SimpleNamespace

import pandas as pd
import pytest

from streamflow_getter.geoglows.exploration import choose_geoglows_neighbors
from streamflow_getter.geoglows.topology import GeoglowsTopology
from streamflow_getter.study_report import format_comparison_report
from streamflow_getter.visualization.geoglows_neighbors import (
    NEIGHBOR_COLORS,
    geoglows_neighbor_figure,
)


def _comparison():
    return SimpleNamespace(
        table=pd.DataFrame(
            {
                "valid_time": pd.to_datetime(
                    ["2025-07-04T03:00Z", "2025-07-04T04:00Z"], utc=True
                ),
                "usgs_streamflow_m3s": [0.0, 2.0],
                "analysis_assim_streamflow_m3s": [1.0, 3.0],
                "geoglows_streamflow_m3s": [1.5, 3.5],
            }
        ),
        ids={"usgs": "08165500", "nwm": 5, "geoglows": 200},
        source_rows={"usgs": 2, "analysis_assim": 2, "geoglows": 2},
        metadata={
            "nwm": {
                "version": "3.0",
                "selection_method": "routelink_exact_compatible",
                "gage_crosswalk_verified_for_version": True,
            },
            "geoglows": {"selection_error": None},
            "drainage_area_comparison": {"message": "Supporting area evidence."},
            "timings_seconds": {
                "total_request_wall": 1.0,
                "per_source": {"usgs": 0.4, "geoglows": 0.5},
            },
        },
        warnings=("Hydrologic equivalence not established.",),
    )


def _exploration():
    topology = GeoglowsTopology(
        pd.DataFrame(
            {
                "LINKNO": [100, 200, 300],
                "DSLINKNO": [200, 300, -1],
                "DSContArea": [1e6, 3e6, 4e6],
            }
        )
    )
    return choose_geoglows_neighbors(topology.immediate_neighbors(200, usgs_area_km2=3))


def test_existing_base_series_and_colors_stay_unchanged():
    comparison = _comparison()
    source = comparison.table.copy(deep=True)
    figure = geoglows_neighbor_figure(comparison, _exploration(), 200)
    assert len(figure.data) == 3
    assert [line.line.color for line in figure.data] == [
        NEIGHBOR_COLORS["usgs"],
        NEIGHBOR_COLORS["nwm"],
        NEIGHBOR_COLORS["nearest"],
    ]
    pd.testing.assert_frame_equal(source, comparison.table)


def test_extra_neighbor_is_added_without_replacing_nearest():
    compare = _comparison()
    additional = pd.DataFrame(
        {
            "valid_time": pd.to_datetime(["2025-07-04T03:00:00Z"], utc=True),
            "streamflow_m3s": [0.0],
        }
    )
    figure = geoglows_neighbor_figure(compare, _exploration(), 100, additional)
    assert len(figure.data) == 4
    assert figure.data[-1].line.dash == "dash"
    assert figure.data[-1].line.color == NEIGHBOR_COLORS["upstream"]
    assert list(figure.data[-1].y) == [0.0]


def test_extra_series_is_required_only_for_neighbor():
    with pytest.raises(ValueError, match="Neighbor data must be fetched"):
        geoglows_neighbor_figure(_comparison(), _exploration(), 100)


def test_format_report_preserves_metadata_and_no_unverified_claims():
    comp = _comparison()
    report = format_comparison_report(comp, retrieval_seconds=1.23)
    assert "08165500 / 5 / 200" in report
    assert "RouteLink release compatibility: VERIFIED" in report
    assert "concurrent, NOT additive" in report
    assert "Hydrologic equivalence not established" in report
    assert "Live B3 retrieval wall time: 1.23 s" in report


def test_report_warns_when_crosswalk_is_provisional():
    comp = _comparison()
    comp.metadata["nwm"]["gage_crosswalk_verified_for_version"] = False
    assert "UNVERIFIED / PROVISIONAL" in format_comparison_report(comp)
