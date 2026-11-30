"""A missing river ID differs from a Zarr data-load failure."""

import pytest

from streamflow_getter.geoglows import streamflow as geo


class _BrokenLoad:
    def sel(self, **_kwargs):
        return self

    def load(self):
        raise KeyError("simulated missing S3 Zarr chunk")


class _MissingRiver:
    def sel(self, **_kwargs):
        raise KeyError("river_id")


def test_load_key_error_is_not_false_missing_river(monkeypatch):
    monkeypatch.setattr(
        geo, "open_geoglows_retrospective_dataset", lambda *_: {"Q": _BrokenLoad()}
    )
    with pytest.raises(
        RuntimeError, match="data load failed after river selection"
    ) as info:
        geo.fetch_geoglows_retrospective(
            770578531, "2025-07-04T03:00:00Z", "2025-07-04T12:00:00Z"
        )
    assert isinstance(info.value.__cause__, KeyError)


def test_missing_river_selection_preserves_existing_message(monkeypatch):
    monkeypatch.setattr(
        geo, "open_geoglows_retrospective_dataset", lambda *_: {"Q": _MissingRiver()}
    )
    with pytest.raises(ValueError, match="GEOGLOWS river ID not found"):
        geo.fetch_geoglows_retrospective(
            770578531, "2025-07-04T03:00:00Z", "2025-07-04T12:00:00Z"
        )
