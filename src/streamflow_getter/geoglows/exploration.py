"""Explore directly connected GEOGLOWS reaches without changing study selection.

Keep river-network connectivity and comparable basin-area evidence in the
backend. The primary station comparison and its original nearest GEOGLOWS
river are never altered by this optional exploratory workflow.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable

import numpy as np
import pandas as pd

from streamflow_getter.geoglows.topology import GeoglowsTopology, ImmediateNeighbors


@dataclass(frozen=True)
class GeoglowsExploration:
    """One-hop neighborhood with a non-authoritative display branch choice."""

    neighbors: ImmediateNeighbors
    principal_upstream_id: int | None
    downstream_id: int | None
    other_upstream_ids: tuple[int, ...]

    @property
    def nearest_river_id(self) -> int:
        return self.neighbors.nearest_river_id

    @property
    def roles(self) -> dict[int, str]:
        """All *real* connected neighbors, including secondary tributaries."""
        roles = {self.nearest_river_id: "nearest"}
        if self.principal_upstream_id is not None:
            roles[self.principal_upstream_id] = "upstream"
        if self.downstream_id is not None:
            roles[self.downstream_id] = "downstream"
        roles.update(dict.fromkeys(self.other_upstream_ids, "other"))
        return roles

    @property
    def primary_table(self) -> pd.DataFrame:
        """Compact nearest/upstream/downstream view (full table is retained)."""
        primary = {
            self.nearest_river_id,
            self.principal_upstream_id,
            self.downstream_id,
        }
        table = self.neighbors.table.loc[
            self.neighbors.table["river_id"].isin(primary)
        ].copy()
        table["relation"] = table["relation"].replace(
            {"upstream": "upstream (principal candidate)"}
        )
        return table.reset_index(drop=True)

    @property
    def full_table(self) -> pd.DataFrame:
        return self.neighbors.table.copy()

    @property
    def warnings(self) -> tuple[str, ...]:
        return self.neighbors.warnings


def choose_geoglows_neighbors(neighbors: ImmediateNeighbors) -> GeoglowsExploration:
    """Choose a *display* branch by largest area, never replace nearest.

    At confluences there are multiple legitimate upstream neighbors. Only
    choose one for the compact three-position view when every candidate has
    a valid contributing area. This is NOT proof of a mainstem or equivalent
    watershed. All branches remain available in ``full_table`` and ``roles``.
    """
    upstream = neighbors.table.loc[neighbors.table["relation"].eq("upstream")]
    principal = None
    if len(upstream) == 1:
        principal = int(upstream.iloc[0]["river_id"])
    elif len(upstream) > 1 and upstream["geoglows_area_km2"].notna().all():
        ranked = upstream.sort_values(
            ["geoglows_area_km2", "river_id"], ascending=[False, True]
        )
        principal = int(ranked.iloc[0]["river_id"])

    other = tuple(int(r) for r in neighbors.upstream_ids if int(r) != principal)
    downstream = neighbors.downstream_ids
    return GeoglowsExploration(
        neighbors=neighbors,
        principal_upstream_id=principal,
        downstream_id=int(downstream[0]) if downstream else None,
        other_upstream_ids=other,
    )


def prepare_geoglows_exploration(
    comparison,
    topology_path: str | Path,
) -> GeoglowsExploration | None:
    """Read regional network evidence for the comparison's original river.

    Returns None if C2 selected no GEOGLOWS reach. A reach missing from the
    provided VPU is an explicit error, not a fabricated upstream/downstream.
    """
    river_id = comparison.ids.get("geoglows")
    if river_id is None:
        return None
    network = GeoglowsTopology.from_parquet(topology_path)
    drainage = comparison.metadata.get("drainage_area_comparison") or {}
    area = drainage.get("reference_area_km2")
    return choose_geoglows_neighbors(
        network.immediate_neighbors(int(river_id), usgs_area_km2=area)
    )


def load_geoglows_neighbor_geometries(
    source: str | Path,
    exploration: GeoglowsExploration,
    *,
    layer: str | None = None,
):
    """Return only selected reach geometries in EPSG:4326 and missing IDs.

    GeoPackage storage is optional; it remains external to the Python wheel.
    Loading only chosen LINKNOs avoids materializing the full regional network.
    """
    import geopandas as gpd

    source_path = Path(source).expanduser()
    if not source_path.is_file():
        raise FileNotFoundError(f"GEOGLOWS regional geometry missing: {source_path}")

    river_ids = tuple(exploration.roles)
    if not river_ids:
        raise ValueError("No GEOGLOWS rivers to visualize")
    # Values are fully validated as integer IDs by the topology resolver.
    ids = ", ".join(str(int(i)) for i in river_ids)
    layer_name = layer or source_path.stem
    frame = gpd.read_file(
        source_path,
        layer=layer_name,
        where=f"LINKNO IN ({ids})",
        engine="pyogrio",
    )
    if "LINKNO" not in frame.columns or frame.crs is None:
        raise ValueError("GEOGLOWS geometry missing LINKNO or CRS")
    if frame["LINKNO"].duplicated().any():
        raise ValueError("Duplicate GEOGLOWS geometry LINKNO")
    present = set(int(i) for i in frame["LINKNO"])
    missing = tuple(sorted(set(river_ids) - present))
    return frame.to_crs("EPSG:4326"), missing


def _validate_neighbor_frame(frame, river_id: int) -> None:
    """Reject corrupt or unsupported extra discharge without fabricating zeros."""
    if not isinstance(frame, pd.DataFrame):
        raise TypeError("GEOGLOWS retrieval must return a DataFrame")
    if frame.empty or not {"valid_time", "streamflow_m3s"}.issubset(frame.columns):
        raise ValueError(f"GEOGLOWS {river_id} returned no usable discharge series")
    if not isinstance(frame["valid_time"].dtype, pd.DatetimeTZDtype):
        raise ValueError("GEOGLOWS valid_time must be timezone-aware")
    if frame["valid_time"].isna().any():
        raise ValueError("GEOGLOWS valid_time contains missing timestamps")
    flows = pd.to_numeric(frame["streamflow_m3s"], errors="coerce")
    if not np.isfinite(flows.to_numpy(dtype=float)).all():
        raise ValueError("GEOGLOWS discharge contains non-finite values")


class GeoglowsNeighborSeries:
    """Fetch only requested neighbors and cache successful discharge data.

    The original nearest river remains in the comparison table. No extra
    remote request is sent for it; a failed neighbor request is not cached.
    """

    def __init__(
        self,
        exploration: GeoglowsExploration,
        *,
        start,
        end,
        fetcher: Callable | None = None,
    ) -> None:
        self.exploration = exploration
        self.start = start
        self.end = end
        self._fetcher = fetcher
        self._cache: dict[int, pd.DataFrame] = {}

    @property
    def cached_ids(self) -> tuple[int, ...]:
        return tuple(self._cache)

    def get(self, river_id: int) -> pd.DataFrame | None:
        """Return an optional *additional* GEOGLOWS neighbor time series."""
        river = int(river_id)
        if river not in self.exploration.roles:
            raise ValueError(f"River {river} is not an immediate selected neighbor")
        if river == self.exploration.nearest_river_id:
            return None
        if river in self._cache:
            return self._cache[river].copy()

        fetcher = self._fetcher
        if fetcher is None:
            from streamflow_getter.geoglows.streamflow import (
                fetch_geoglows_retrospective,
            )

            fetcher = fetch_geoglows_retrospective
        frame = fetcher(river, self.start, self.end)
        _validate_neighbor_frame(frame, river)
        self._cache[river] = frame.copy()
        return frame.copy()
