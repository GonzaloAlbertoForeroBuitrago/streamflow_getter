"""Offline smoke checks; no large-data downloads or live GEOGLOWS calls."""

import pandas as pd
import pytest

from streamflow_getter.quickstart import (
    SAMPLE_END_UTC,
    SAMPLE_RIVER_ID,
    SAMPLE_START_UTC,
    sample_discharge,
)


def test_sample_discharge_keeps_native_river_id_and_window():
    calls = []
    data = pd.DataFrame(
        {
            "valid_time": [pd.Timestamp("2025-07-04T03:00Z")],
            "streamflow_m3s": [1.22],
            "source_id": [str(SAMPLE_RIVER_ID)],
        }
    )

    def fake_fetch(river_id, start, end):
        calls.append((river_id, start, end))
        return data

    result = sample_discharge(fake_fetch)
    assert result.equals(data)
    assert calls == [(SAMPLE_RIVER_ID, SAMPLE_START_UTC, SAMPLE_END_UTC)]


def test_sample_discharge_rejects_empty_response_and_does_not_invent_zeroes():
    def empty(*_):
        return pd.DataFrame(columns=["valid_time", "streamflow_m3s", "source_id"])

    with pytest.raises(ValueError, match="no usable"):
        sample_discharge(empty)


def test_sample_discharge_propagates_network_failure():
    def failure(*_):
        raise ConnectionError("simulated remote outage")

    with pytest.raises(ConnectionError, match="simulated remote outage"):
        sample_discharge(failure)


def test_missing_optional_dependency_is_reported_before_importing_ui(monkeypatch):
    from streamflow_getter import quickstart

    def fake_import(name):
        if name == "pyarrow":
            raise ImportError("missing by design")
        return object()

    monkeypatch.setattr(quickstart.importlib, "import_module", fake_import)
    status = quickstart.check_environment()
    assert status.missing_extras == ("pyarrow",)
    assert not status.imported_apis
    assert not status.ready
