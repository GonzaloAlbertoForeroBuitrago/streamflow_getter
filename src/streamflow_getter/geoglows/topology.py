"""One-hop GEOGLOWS V2 network exploration and drainage-area comparisons.

This module never replaces the independently selected nearest GEOGLOWS reach.
It uses the model's LINKNO -> DSLINKNO topology; its output is exploratory.
Only the downstream-end contributing area (DSContArea, m^2) is compared
consistently across all three positions (nearest, upstream, downstream).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

_REQUIRED = ("LINKNO", "DSLINKNO", "DSContArea")
_OPTIONAL = ("USContArea", "LengthGeodesicMeters", "VPUCode")
_RESULT_COLUMNS = (
    "relation",
    "river_id",
    "geoglows_area_km2",
    "usgs_area_km2",
    "area_absolute_difference_km2",
    "area_difference_pct_of_usgs",
    "length_m",
)


def _positive_area(value: float | None) -> float | None:
    """Treat missing/invalid drainage area as unavailable, never zero."""
    if value is None or pd.isna(value):
        return None
    number = float(value)
    return number if np.isfinite(number) and number > 0 else None


def _integer_ids(series: pd.Series, *, name: str, allow_terminal: bool) -> pd.Series:
    """Reject missing, fractional and invalid IDs instead of truncating them."""
    numeric = pd.to_numeric(series, errors="raise")
    if numeric.isna().any() or not np.isfinite(numeric.to_numpy(dtype=float)).all():
        raise ValueError(f"{name} contains missing/nonfinite IDs")
    integral = numeric.astype("int64")
    if not numeric.eq(integral).all():
        raise ValueError(f"{name} contains fractional IDs")
    if allow_terminal:
        if integral.lt(-1).any():
            raise ValueError(f"{name} contains invalid negative IDs")
    elif integral.le(0).any():
        raise ValueError(f"{name} must contain positive river IDs")
    return integral


@dataclass(frozen=True)
class ImmediateNeighbors:
    """Nearest, immediate upstream branches, and immediate downstream reach."""

    nearest_river_id: int
    table: pd.DataFrame
    warnings: tuple[str, ...]
    source: str | None = None

    @property
    def closest_area_river_id(self) -> int | None:
        """Exploratory area match; never changes nearest_river_id."""
        valid = self.table.dropna(subset=["area_absolute_difference_km2"])
        if valid.empty:
            return None
        ranked = valid.sort_values(["area_absolute_difference_km2", "river_id"])
        return int(ranked.iloc[0]["river_id"])

    @property
    def upstream_ids(self) -> tuple[int, ...]:
        return tuple(self.table.loc[self.table["relation"].eq("upstream"), "river_id"])

    @property
    def downstream_ids(self) -> tuple[int, ...]:
        return tuple(
            self.table.loc[self.table["relation"].eq("downstream"), "river_id"]
        )


class GeoglowsTopology:
    """Read GEOGLOWS topology once; answer all one-hop searches locally."""

    def __init__(self, metadata: pd.DataFrame, *, source: str | None = None) -> None:
        missing = set(_REQUIRED) - set(metadata.columns)
        if missing:
            raise ValueError(
                f"GEOGLOWS metadata lacks topology columns: {sorted(missing)}"
            )

        available = [c for c in (*_REQUIRED, *_OPTIONAL) if c in metadata]
        frame = metadata.loc[:, available].copy()
        frame["LINKNO"] = _integer_ids(
            frame["LINKNO"], name="LINKNO", allow_terminal=False
        )
        frame["DSLINKNO"] = _integer_ids(
            frame["DSLINKNO"], name="DSLINKNO", allow_terminal=True
        )
        if frame["LINKNO"].duplicated().any():
            raise ValueError("GEOGLOWS LINKNO contains duplicate river IDs")
        frame["DSContArea"] = pd.to_numeric(frame["DSContArea"], errors="coerce")
        if "LengthGeodesicMeters" in frame:
            frame["LengthGeodesicMeters"] = pd.to_numeric(
                frame["LengthGeodesicMeters"], errors="coerce"
            )

        self._frame = frame.set_index("LINKNO", drop=True)
        self.source = source

    @classmethod
    def from_parquet(cls, path: str | Path) -> GeoglowsTopology:
        """Read only topology/area columns from the official local metadata."""
        import pyarrow.parquet as pq

        destination = Path(path).expanduser()
        if not destination.is_file():
            raise FileNotFoundError(
                f"GEOGLOWS metadata not found: {destination}. Download the official "
                "package-metadata-table.parquet once and keep it outside Git."
            )
        names = set(pq.ParquetFile(destination).schema_arrow.names)
        missing = set(_REQUIRED) - names
        if missing:
            raise ValueError(
                f"Metadata file has no LINKNO/DSLINKNO/DSContArea topology: {sorted(missing)}. "
                "Use an official streams_VPU GeoPackage or a compatible network table."
            )
        columns = [c for c in (*_REQUIRED, *_OPTIONAL) if c in names]
        frame = pd.read_parquet(destination, columns=columns)
        return cls(frame, source=str(destination.resolve()))

    def immediate_neighbors(
        self,
        nearest_river_id: int,
        *,
        usgs_area_km2: float | None = None,
    ) -> ImmediateNeighbors:
        """One hop only; never rank or replace the nearest river automatically."""
        if (
            isinstance(nearest_river_id, bool)
            or int(nearest_river_id) != nearest_river_id
        ):
            raise ValueError("nearest_river_id must be an integer")
        anchor = int(nearest_river_id)
        if anchor not in self._frame.index:
            raise KeyError(
                f"Nearest GEOGLOWS river {anchor} is not in the metadata table"
            )

        usgs_area = _positive_area(usgs_area_km2)
        warnings = []
        if usgs_area is None:
            warnings.append("USGS drainage area unavailable; area differences omitted.")

        direct_upstream = sorted(
            int(value)
            for value in self._frame.index[self._frame["DSLINKNO"].eq(anchor)]
        )
        downstream = int(self._frame.at[anchor, "DSLINKNO"])
        neighbor_pairs = [("nearest", anchor)]
        neighbor_pairs.extend(("upstream", value) for value in direct_upstream)
        if downstream > 0:
            if downstream in self._frame.index:
                neighbor_pairs.append(("downstream", downstream))
            else:
                warnings.append(
                    f"Downstream river {downstream} is not in the loaded metadata; "
                    "do not assume the nearest reach is an outlet."
                )
        elif downstream == -1:
            warnings.append("Nearest reach is marked as an outlet (DSLINKNO=-1).")
        else:
            warnings.append("Nearest reach has no positive downstream link ID.")
        if len(direct_upstream) > 1:
            warnings.append(
                "Multiple immediate upstream branches: no automatic branch selection."
            )

        records = [
            self._area_record(relation, river_id, usgs_area)
            for relation, river_id in neighbor_pairs
        ]
        table = pd.DataFrame.from_records(records, columns=_RESULT_COLUMNS)
        return ImmediateNeighbors(anchor, table, tuple(warnings), source=self.source)

    def _area_record(
        self, relation: str, river_id: int, usgs_area: float | None
    ) -> dict:
        """Same DSContArea (downstream end) basis for every candidate."""
        row = self._frame.loc[river_id]
        native_area = _positive_area(row["DSContArea"])
        area = None if native_area is None else native_area / 1_000_000.0
        difference = abs(area - usgs_area) if area and usgs_area else None
        length = _positive_area(row.get("LengthGeodesicMeters"))
        return {
            "relation": relation,
            "river_id": river_id,
            "geoglows_area_km2": area,
            "usgs_area_km2": usgs_area,
            "area_absolute_difference_km2": difference,
            "area_difference_pct_of_usgs": (
                100 * difference / usgs_area if difference is not None else None
            ),
            "length_m": length,
        }
