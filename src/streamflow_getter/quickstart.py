"""Quick package smoke checks before downloading large spatial model datasets.

The offline 'check' mode verifies the installed extras and package APIs. The
optional 'sample' mode fetches actual GEOGLOWS discharge remotely for one known
river/time window. Neither mode creates or modifies NWM/GEOGLOWS data files.
"""

from __future__ import annotations

import argparse
import importlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from typing import Any

REQUIRED_EXTRAS = (
    "geopandas",
    "pyogrio",
    "pyarrow",
    "ipykernel",
    "ipyleaflet",
    "ipywidgets",
    "nbformat",
    "plotly",
    "h5netcdf",
    "h5py",
)
SAMPLE_RIVER_ID = 770578531
SAMPLE_START_UTC = "2025-07-04T03:00:00Z"
SAMPLE_END_UTC = "2025-07-04T12:00:00Z"


@dataclass(frozen=True, slots=True)
class QuickstartStatus:
    package_version: str
    missing_extras: tuple[str, ...]
    imported_apis: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return not self.missing_extras


def check_environment() -> QuickstartStatus:
    """Check the complete notebook installation without external data access."""
    try:
        installed_version = version("streamflow-getter")
    except PackageNotFoundError:
        installed_version = "not installed as distribution"
    missing = []
    for dependency in REQUIRED_EXTRAS:
        try:
            importlib.import_module(dependency)
        except ImportError:
            missing.append(dependency)
    if missing:
        return QuickstartStatus(installed_version, tuple(missing), ())

    from streamflow_getter import ComparisonResult, StreamflowClient
    from streamflow_getter.geoglows.exploration import prepare_geoglows_exploration
    from streamflow_getter.study_setup import StudyConfiguration
    from streamflow_getter.visualization.geoglows_neighbors import (
        GeoglowsNeighborExplorer,
    )

    api = (
        ComparisonResult.__name__,
        StreamflowClient.__name__,
        StudyConfiguration.__name__,
        prepare_geoglows_exploration.__name__,
        GeoglowsNeighborExplorer.__name__,
    )
    return QuickstartStatus(installed_version, (), api)


def sample_discharge(fetcher: Callable[..., Any] | None = None) -> Any:
    """Retrieve a 9-hour real, explicitly identified GEOGLOWS example.

    No manufactured values or hidden fallback if S3 is unavailable.
    """
    if fetcher is None:
        from streamflow_getter.geoglows.streamflow import fetch_geoglows_retrospective

        fetcher = fetch_geoglows_retrospective
    frame = fetcher(SAMPLE_RIVER_ID, SAMPLE_START_UTC, SAMPLE_END_UTC)
    expected = {"valid_time", "streamflow_m3s", "source_id"}
    if not expected.issubset(frame.columns) or frame.empty:
        raise ValueError("GEOGLOWS quickstart returned no usable discharge series")
    return frame


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=("check", "sample"), nargs="?", default="check"
    )
    args = parser.parse_args(argv)
    if args.command == "check":
        status = check_environment()
        print("Streamflow Getter:", status.package_version)
        print("Package APIs:", ", ".join(status.imported_apis))
        if status.missing_extras:
            print(
                "Missing optional notebook/spatial/parquet extras:",
                ", ".join(status.missing_extras),
            )
            print(
                "Install from repository with: uv sync --locked --extra operational --extra spatial --extra parquet --extra notebook"
            )
            return 1
        print(
            "PASS: Notebook environment ready; no external datasets required for this check."
        )
        return 0
    frame = sample_discharge()
    print(f"PASS: Live GEOGLOWS river {SAMPLE_RIVER_ID}: {len(frame)} UTC samples")
    print(frame[["valid_time", "streamflow_m3s"]].to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
