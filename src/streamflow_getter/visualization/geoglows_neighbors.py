"""Optional ipyleaflet/Plotly view of one-hop GEOGLOWS exploration.

The network lookup, basin-area evidence and discharge fetching live in the
backend. This module only presents them in a reusable Jupyter widget. Its
optional GUI dependencies are imported lazily.
"""

from __future__ import annotations

import asyncio
from html import escape
from time import perf_counter

import pandas as pd

from streamflow_getter.geoglows.exploration import (
    GeoglowsNeighborSeries,
    load_geoglows_neighbor_geometries,
)

NEIGHBOR_COLORS = {
    "nearest": "#e67e22",
    "upstream": "#b45309",
    "downstream": "#efb366",
    "other": "#9299a2",
    "nwm": "#1f77b4",
    "usgs": "#222222",
}


def _original_series_color(column: str) -> str:
    """Preserve the existing notebook's source palette and product colors."""
    lower = column.casefold()
    for word, color in (
        ("geoglows", NEIGHBOR_COLORS["nearest"]),
        ("usgs", NEIGHBOR_COLORS["usgs"]),
        ("analysis_assim_no_da", "#6baed6"),
        ("analysis_assim", NEIGHBOR_COLORS["nwm"]),
        ("short_range", "#2ca02c"),
    ):
        if word in lower:
            return color
    return NEIGHBOR_COLORS["nwm"]


def _add_original_traces(chart, comparison) -> None:
    """Show original three-source data unchanged, using established colors."""
    for column in comparison.table.columns:
        if column.endswith("streamflow_m3s"):
            chart.add_scatter(
                x=comparison.table["valid_time"],
                y=comparison.table[column],
                name=column.removesuffix("_streamflow_m3s"),
                line={"color": _original_series_color(column)},
                mode="lines+markers",
            )


def geoglows_neighbor_figure(comparison, exploration, river_id, additional=None):
    """Plot original UTC series and one optional neighbor without resampling."""
    import plotly.graph_objects as go

    river = int(river_id)
    roles = exploration.roles
    if river not in roles:
        raise ValueError(f"River {river} is not in this exploration")
    if river != exploration.nearest_river_id and additional is None:
        raise ValueError("Neighbor data must be fetched before plotting")
    if "valid_time" not in comparison.table:
        raise ValueError("Comparison table lacks UTC valid_time")

    chart = go.Figure()
    _add_original_traces(chart, comparison)
    if additional is not None and not additional.empty:
        chart.add_scatter(
            x=pd.to_datetime(additional["valid_time"], utc=True),
            y=additional["streamflow_m3s"],
            name=f"GEOGLOWS {roles[river]} · {river}",
            line={"color": NEIGHBOR_COLORS[roles[river]], "dash": "dash"},
            mode="lines+markers",
        )
    gage = comparison.ids.get("usgs") or "point"
    chart.update_layout(
        title=f"USGS {gage} | GEOGLOWS {roles[river]} · {river}",
        xaxis_title="Valid time (UTC)",
        yaxis_title="Discharge (m³/s)",
        hovermode="x unified",
        legend_title="Original data and optional neighbor",
    )
    return chart


class GeoglowsNeighborExplorer:
    """Reusable one-hop map, area comparison and optional discharge chart.

    A map click selects a river. Only clicking Plot fetches extra discharge.
    Existing nearest and other original source data are never overwritten.
    """

    def __init__(
        self,
        comparison,
        study,
        exploration,
        geometry_path,
        *,
        slow_notice_seconds: float = 10.0,
    ) -> None:
        import ipywidgets as widgets
        from IPython.display import display

        self._widgets = widgets
        self._display = display
        self.comparison = comparison
        self.exploration = exploration
        self.series = GeoglowsNeighborSeries(
            exploration, start=study.start, end=study.end
        )
        self.slow_notice_seconds = float(slow_notice_seconds)
        if self.slow_notice_seconds <= 0:
            raise ValueError("slow_notice_seconds must be positive")
        self._pending = None
        self._closed = False

        self.map, self.map_message, self._extra_layers = self._make_map(geometry_path)
        self.river_choice, self.plot_button, self.other_toggle = self._make_controls()
        self.status = widgets.HTML("Select a river, then click Plot selected reach.")
        self.plot_output = widgets.Output()
        self.area_output = widgets.Output()
        self.widget = self._make_layout()
        self._show_plot(exploration.nearest_river_id, None)

    def _make_map(self, geometry_path):
        from ipyleaflet import CircleMarker, GeoJSON, Map

        loc = self.comparison.metadata.get("point_epsg4326") or {}
        station_lat, station_lon = float(loc["latitude"]), float(loc["longitude"])
        neighbor_map = Map(
            center=(station_lat, station_lon),
            zoom=11,
            scroll_wheel_zoom=True,
            layout=self._widgets.Layout(height="430px"),
        )
        nwm = self.comparison.geometries.get("nwm")
        if hasattr(nwm, "__geo_interface__"):
            nwm = nwm.__geo_interface__
        if isinstance(nwm, dict) and nwm.get("type"):
            neighbor_map.add(
                GeoJSON(
                    data=nwm,
                    style={"color": NEIGHBOR_COLORS["nwm"], "weight": 3},
                )
            )

        lines, missing = load_geoglows_neighbor_geometries(
            geometry_path, self.exploration
        )
        extra_layers = self._add_geoglows_lines(neighbor_map, lines)
        neighbor_map.add(
            CircleMarker(
                location=(station_lat, station_lon),
                radius=7,
                color=NEIGHBOR_COLORS["usgs"],
                fill_color=NEIGHBOR_COLORS["usgs"],
                fill_opacity=0.95,
            )
        )
        message = self._widgets.HTML(
            "Click a colored river to inspect its ID and drainage area."
        )
        if missing:
            message.value += (
                "<p>Geometry unavailable for rivers: "
                + ", ".join(map(str, missing))
                + "</p>"
            )
        return neighbor_map, message, extra_layers

    def _add_geoglows_lines(self, neighbor_map, lines):
        from ipyleaflet import GeoJSON
        from shapely.geometry import mapping

        alternative_layers = []
        for river in lines.itertuples(index=False):
            river_id = int(river.LINKNO)
            role = self.exploration.roles[river_id]
            if river.geometry is None or river.geometry.is_empty:
                continue
            style = {"color": NEIGHBOR_COLORS[role], "weight": 6}
            if role == "other":
                style = {
                    "color": NEIGHBOR_COLORS["other"],
                    "weight": 3,
                    "dashArray": "6,5",
                }
            layer = GeoJSON(
                data={
                    "type": "Feature",
                    "properties": {"river_id": river_id, "relation": role},
                    "geometry": mapping(river.geometry),
                },
                style=style,
            )
            layer.on_click(self._on_map_click)
            if role == "other":
                alternative_layers.append(layer)
            else:
                neighbor_map.add(layer)
        return alternative_layers

    def _make_controls(self):
        widgets = self._widgets
        explore = self.exploration
        options = [(f"Nearest · {explore.nearest_river_id}", explore.nearest_river_id)]
        if explore.principal_upstream_id is not None:
            options.append(
                (
                    f"Upstream principal · {explore.principal_upstream_id}",
                    explore.principal_upstream_id,
                )
            )
        if explore.downstream_id is not None:
            options.append(
                (f"Downstream · {explore.downstream_id}", explore.downstream_id)
            )
        options.extend(
            (f"Other upstream tributary · {i}", i) for i in explore.other_upstream_ids
        )
        choice = widgets.Dropdown(options=options, description="GEOGLOWS:")
        button = widgets.Button(description="Plot selected reach", button_style="info")
        button.on_click(self._on_plot)
        toggle = None
        if self._extra_layers:
            toggle = widgets.Checkbox(
                value=False,
                description="Show other upstream tributaries",
                indent=False,
            )
            toggle.observe(self._toggle_other_branches, names="value")
        return choice, button, toggle

    def _make_layout(self):
        widgets = self._widgets
        with self.area_output:
            self._display(
                self.exploration.primary_table.style.format(
                    {
                        "geoglows_area_km2": "{:.3f}",
                        "usgs_area_km2": "{:.3f}",
                        "area_absolute_difference_km2": "{:.3f}",
                        "area_difference_pct_of_usgs": "{:.2f}",
                        "length_m": "{:.1f}",
                    },
                    na_rep="unavailable",
                ).hide(axis="index")
            )
        legend = widgets.HTML(
            "<b>Map:</b> 🔵 NWM · ⚫ USGS · 🟠 GEOGLOWS nearest · "
            "<span style='color:#b45309'>━ Upstream principal</span> · "
            "<span style='color:#efb366'>━ Downstream</span> · "
            "<span style='color:#9299a2'>┄ Other upstream tributary (optional)</span>"
        )
        controls = [self.other_toggle] if self.other_toggle is not None else []
        return widgets.VBox(
            [
                legend,
                widgets.HTML("<b>USGS vs GEOGLOWS area (exploratory)</b>"),
                self.area_output,
                *controls,
                self.map,
                self.map_message,
                widgets.HBox([self.river_choice, self.plot_button]),
                self.status,
                self.plot_output,
            ]
        )

    def _toggle_other_branches(self, change) -> None:
        for layer in self._extra_layers:
            if change["new"]:
                self.map.add(layer)
            else:
                self.map.remove(layer)

    def _on_map_click(self, event=None, feature=None, **kwargs) -> None:
        if not feature:
            return
        river_id = int(feature["properties"]["river_id"])
        table = self.exploration.full_table
        row = table.loc[table["river_id"].eq(river_id)]
        area = row.iloc[0]["geoglows_area_km2"] if not row.empty else None
        area_text = f"{area:.2f} km²" if pd.notna(area) else "unavailable"
        self.map_message.value = (
            f"<b>GEOGLOWS {river_id}</b> | "
            f"{escape(self.exploration.roles[river_id])} | DSContArea {area_text}"
        )
        self.river_choice.value = river_id
        self.status.value = "River selected. Click Plot selected reach for its data."

    def _show_plot(self, river_id: int, additional) -> None:
        chart = geoglows_neighbor_figure(
            self.comparison, self.exploration, river_id, additional
        )
        with self.plot_output:
            self.plot_output.clear_output(wait=True)
            self._display(chart)

    def _show_error(self, river_id: int, error: Exception) -> None:
        cause = error.__cause__
        detail = f"{type(error).__name__}: {str(error)[:240]}"
        if cause is not None:
            detail += f" | Cause: {type(cause).__name__}: {str(cause)[:140]}"
        self.status.value = (
            f"GEOGLOWS {river_id} unavailable; original data preserved. "
            "Select Plot again to retry."
        )
        with self.plot_output:
            print(f"WARNING: {detail}")
            print("This is a retrieval failure, not zero streamflow.")

    async def _plot_async(self, river_id: int) -> None:
        self.plot_button.disabled = True
        started = perf_counter()
        future = asyncio.create_task(asyncio.to_thread(self.series.get, river_id))
        try:
            try:
                data = await asyncio.wait_for(
                    asyncio.shield(future), timeout=self.slow_notice_seconds
                )
            except TimeoutError:
                self.status.value = (
                    f"NOTICE: GEOGLOWS {river_id} is taking longer than "
                    f"{self.slow_notice_seconds:g} seconds. Still waiting; "
                    "this is not a hard timeout or missing data."
                )
                data = await future
            if not self._closed:
                self._show_plot(river_id, data)
                self.status.value = (
                    f"GEOGLOWS {river_id} displayed in "
                    f"{perf_counter() - started:.2f} s; original nearest unchanged."
                )
        except Exception as exc:
            if not self._closed:
                self._show_error(river_id, exc)
        finally:
            self.plot_button.disabled = False
            self._pending = None

    def _on_plot(self, _) -> None:
        if self._pending is not None or self._closed:
            return
        river_id = int(self.river_choice.value)
        if river_id == self.exploration.nearest_river_id:
            self._show_plot(river_id, None)
            self.status.value = "Original nearest GEOGLOWS series reused (no request)."
            return
        if river_id in self.series.cached_ids:
            self._show_plot(river_id, self.series.get(river_id))
            self.status.value = "Cached neighbor series reused (no request)."
            return
        self.status.value = f"Requesting GEOGLOWS {river_id}..."
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                data = self.series.get(river_id)
            except Exception as exc:
                self._show_error(river_id, exc)
            else:
                self._show_plot(river_id, data)
                self.status.value = f"Displayed GEOGLOWS {river_id}."
        else:
            self._pending = loop.create_task(self._plot_async(river_id))

    def close(self) -> None:
        """Detach the view; an already-started remote read cannot be stopped."""
        self._closed = True
        if self._pending is not None:
            self._pending.cancel()
        self.widget.close()
        self.map.close()
