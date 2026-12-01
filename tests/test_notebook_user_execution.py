"""Execute notebook failure/resume paths without downloading scientific data."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from streamflow_getter import ComparisonResult


@pytest.fixture(scope="module")
def notebook_cells():
    path = (
        Path(__file__).resolve().parents[1]
        / "examples/streamflow_getter_package_demo.ipynb"
    )
    notebook = json.loads(path.read_text(encoding="utf-8"))
    return {cell["id"]: "".join(cell["source"]) for cell in notebook["cells"]}


def _previous_query_state():
    """Represent an earlier completed query and its still-open views."""
    events = []
    river_view = SimpleNamespace(
        task=SimpleNamespace(cancel=lambda: events.append("cancel explorer")),
        close=lambda: events.append("close explorer"),
    )
    geoglows_view = SimpleNamespace(close=lambda: events.append("close neighbors"))
    namespace = {
        name: object()
        for name in (
            "study",
            "comparison",
            "record",
            "meta",
            "neighbor_exploration",
            "feature_id",
            "save_location",
            "retrieval_seconds",
        )
    }
    namespace.update(river_view=river_view, geoglows_view=geoglows_view)
    return namespace, events


def _assert_previous_query_is_unavailable(namespace, events):
    for name in (
        "comparison",
        "record",
        "meta",
        "neighbor_exploration",
        "feature_id",
        "save_location",
        "retrieval_seconds",
        "river_view",
        "geoglows_view",
    ):
        assert namespace.get(name) is None, name
    assert events == ["cancel explorer", "close explorer", "close neighbors"]


def test_failed_study_initialization_invalidates_the_previous_query(notebook_cells):
    namespace, events = _previous_query_state()
    exec(notebook_cells["research-settings"], namespace)

    def fail_study(reference_utc):
        raise ValueError("injected unavailable network input")

    namespace.update(
        setup=SimpleNamespace(summary=lambda **kwargs: "Configured local inputs"),
        settings={},
        revision="test-revision",
        StreamflowClient=lambda *args, **kwargs: SimpleNamespace(study=fail_study),
    )
    with pytest.raises(ValueError, match="unavailable network input"):
        exec(notebook_cells["init-backend"], namespace)

    assert namespace["study"] is None
    _assert_previous_query_is_unavailable(namespace, events)


def test_failed_station_rerun_cannot_reuse_old_data_or_save_it(notebook_cells):
    namespace, events = _previous_query_state()
    saved = []

    def fail_retrieval(gage_id):
        raise ConnectionError("injected provider failure")

    current_study = SimpleNamespace(
        compare_station=fail_retrieval,
        save_record=lambda record: saved.append(record),
    )
    namespace.update(
        study=current_study,
        ComparisonResult=ComparisonResult,
        USGS_GAGE="08165500",
        REFERENCE_UTC="2025-07-04T06:00:00Z",
        SAVE_STATION_AFTER_QUERY=True,
    )
    with pytest.raises(ConnectionError, match="injected provider failure"):
        exec(notebook_cells["reference-retrieve"], namespace)

    assert namespace["study"] is current_study
    assert namespace["notice"].finished.is_set()
    assert saved == []
    _assert_previous_query_is_unavailable(namespace, events)


@pytest.mark.parametrize("feature_id", [None, 12345])
def test_cache_diagnostic_runs_without_the_optional_access_cell(
    notebook_cells, tmp_path, feature_id
):
    calls = []
    reference = pd.Timestamp("2025-07-04T06:00:00Z")

    def benchmark_cache(reference_utc, selected_reach, **kwargs):
        calls.append((reference_utc, selected_reach, kwargs))
        return {
            "requests": [
                {
                    "iteration": iteration,
                    "ok": True,
                    "method": "unit-test reader",
                    "seconds": 0.01,
                    "streamflow_m3s": 1.0,
                }
                for iteration in (1, 2)
            ],
            "equal_within_tolerance": True,
        }

    namespace = {
        "meta": {
            "ids": {"nwm": feature_id},
            "timings_seconds": {"total_request_wall": 0.1, "per_source": {}},
        },
        "study": SimpleNamespace(reference=reference, workspace=tmp_path),
        "SAMPLE_LEAD_HOUR": 1,
        "benchmark_cache": benchmark_cache,
    }
    exec(notebook_cells["e3-cache"], namespace)

    if feature_id is None:
        assert calls == []
    else:
        assert calls == [
            (
                reference.isoformat(),
                feature_id,
                {"lead_hour": 1, "cache_dir": tmp_path / "reference_cache"},
            )
        ]


def test_missing_routelink_stops_setup_but_preserves_the_parent_shell(
    notebook_cells, tmp_path
):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("The documented terminal workflow requires bash-compatible shells")
    blocks = re.findall(
        r"```bash\n(.*?)\n```", notebook_cells["session-description"], re.S
    )
    block = next(item for item in blocks if "routelink_resources manifest" in item)
    (tmp_path / "streamflow_getter").mkdir()
    script = (
        "uv() { printf 'unexpected package invocation\\n'; return 99; }\n"
        + block
        + "\nsg_block_status=$?\n"
        + "printf 'block-status=%s\\n' \"$sg_block_status\"\n"
        + "printf 'parent-shell-survived\\n'\n"
    )
    result = subprocess.run(
        [bash, "-c", script],
        env={**os.environ, "SG_WORK": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    assert result.returncode == 0, result.stderr
    assert "Missing RouteLink input" in result.stdout
    assert "block-status=1" in result.stdout
    assert "parent-shell-survived" in result.stdout
    assert "unexpected package invocation" not in result.stdout
