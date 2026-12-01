"""Keep the selected river's region through the public study result."""

from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from streamflow_getter import station_comparison as sc


@pytest.mark.parametrize(
    ("gage", "nwm_id", "river_id", "vpu"),
    [
        ("08165500", 3586192, 770578531, 715),
        ("05454500", 11916315, 760637998, 714),
        ("05454500", 11916315, 760637998, None),
    ],
)
def test_study_preserves_selected_region_without_changing_flows(
    tmp_path, monkeypatch, gage, nwm_id, river_id, vpu
):
    route = tmp_path / "RouteLink_CONUS.nc"
    monkeypatch.setattr(sc, "validate_hydrofabric_crs", lambda *_: None)
    monkeypatch.setattr(
        sc,
        "_load_route_index",
        lambda *_: (True, route, {gage: nwm_id}, {"network_version": "3.0"}),
    )
    monkeypatch.setattr(
        sc,
        "fetch_usgs_monitoring_location",
        lambda *_a, **_k: {"longitude": -91.541, "latitude": 41.6567},
    )
    geometry = {
        "type": "LineString",
        "coordinates": [[-91.541, 41.656], [-91.541, 41.657]],
    }
    candidate = {
        "river_id": river_id,
        "distance_m": 29.0,
        "geometry": geometry,
    }
    if vpu is not None:
        candidate["vpu"] = vpu
    monkeypatch.setattr(sc, "nearest_geoglows_reach", lambda *_a, **_k: candidate)
    times = pd.to_datetime(["2025-07-04T06:00:00Z", "2025-07-04T07:00:00Z"])
    frame = pd.DataFrame(
        {
            "valid_time": times,
            "streamflow_m3s": [0.0, 2.5],
            "unit": "m3/s",
            "time_support": "hourly_mean",
            "aggregation": "mean",
            "interval_start": times,
            "interval_end": times + pd.Timedelta(hours=1),
        }
    )
    response = SimpleNamespace(
        series={"GEOGLOWS retrospective": frame},
        source_timings_seconds={"GEOGLOWS retrospective": 0.1},
        total_elapsed_seconds=0.1,
    )
    monkeypatch.setattr(sc, "fetch_multi_source_streamflow", lambda *_a, **_k: response)
    monkeypatch.setattr(sc, "_read_geojson", lambda *_a, **_k: None)
    study = sc.StreamflowStudy(
        {
            "routelink": str(route),
            "hydrofabric": str(tmp_path / "hydrofabric.gdb"),
            "workspace": str(tmp_path / "results"),
        },
        reference_utc="2025-07-04T06:00:00Z",
        auto_save=False,
    )

    result = study.compare_station(gage)

    assert result["metadata"]["geoglows"]["vpu"] == vpu
    assert result["metadata"]["geoglows"]["distance_m"] == 29.0
    assert result["metadata"]["ids"] == {
        "usgs": gage,
        "nwm": nwm_id,
        "geoglows": river_id,
    }
    assert result["geoglows_geometry"] == geometry
    assert result["table"]["GEOGLOWS retrospective_streamflow_m3s"].tolist() == [
        0.0,
        2.5,
    ]
    assert result["table"]["valid_time"].tolist() == list(times)
    assert not Path(study.workspace).exists()
