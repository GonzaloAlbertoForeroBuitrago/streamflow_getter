"""Concise provenance and timing reports for a multi-source streamflow study.

Reports format existing metadata only; they do not change any scientific
result, time alignment, source selection or data-validity decision.
"""

from __future__ import annotations

from pathlib import Path


def _route_status(ids: dict, model: dict) -> str:
    matched = model.get("gage_crosswalk_verified_for_version")
    if matched is True:
        return "RouteLink release compatibility: VERIFIED for selected NWM release"
    if ids.get("nwm") is not None:
        return (
            "RouteLink release compatibility: UNVERIFIED / PROVISIONAL "
            "(not proof of a wrong reach)"
        )
    return "RouteLink selection: NO NWM reach assigned"


def _timing_lines(metadata: dict, retrieval_seconds: float | None) -> list[str]:
    timings = metadata.get("timings_seconds") or {}
    per_source = timings.get("per_source") or {}
    lines = []
    if retrieval_seconds is not None:
        lines.append(f"Live B3 retrieval wall time: {retrieval_seconds:.2f} s")
    if isinstance(timings.get("total_request_wall"), (float, int)):
        lines.append(
            f"Backend request wall time: {timings['total_request_wall']:.2f} s"
        )
    lines.append("Per-provider times (concurrent, NOT additive):")
    for provider, elapsed in per_source.items():
        if isinstance(elapsed, (float, int)):
            lines.append(f"  {provider}: {elapsed:.2f} s")
    spatial = metadata.get("geoglows_spatial_seconds")
    if isinstance(spatial, (float, int)):
        lines.append(f"GEOGLOWS spatial lookup: {spatial:.2f} s")
    return lines


def _save_status(save_location, save_requested: bool) -> str:
    if save_location is not None:
        return f"Station saved: {save_location}"
    if save_requested:
        return "Station save requested, but no completed save was reported"
    return "Station save: not requested (map Save remains available)"


def format_comparison_report(
    comparison,
    *,
    retrieval_seconds: float | None = None,
    save_location: str | Path | None = None,
    save_requested: bool = False,
) -> str:
    """Summarize existing comparison and warnings without re-fetching data."""
    metadata = comparison.metadata
    ids = comparison.ids
    model = metadata.get("nwm") or {}
    geoglows = metadata.get("geoglows") or {}
    drainage = metadata.get("drainage_area_comparison") or {}

    lines = [
        "=== STREAMFLOW GETTER | REFERENCE STATION ===",
        "USGS / NWM / GEOGLOWS: "
        f"{ids.get('usgs')} / {ids.get('nwm')} / {ids.get('geoglows')}",
        f"NWM version: {model.get('version', 'not reported')}",
        f"NWM selection: {model.get('selection_method', 'not reported')}",
        _route_status(ids, model),
    ]
    if drainage.get("message"):
        lines.append(f"Drainage-area context: {drainage['message']}")
    lines.append(f"Available discharge samples: {dict(comparison.source_rows)}")
    lines.extend(_timing_lines(metadata, retrieval_seconds))

    error = geoglows.get("selection_error")
    if error:
        lines.append(f"GEOGLOWS lookup unavailable: {error}")
        lines.append("Missing GEOGLOWS values are NOT zero streamflow.")
    if comparison.warnings:
        lines.append("Scientific limitations (not necessarily retrieval errors):")
        lines.extend(f"  - {warning}" for warning in comparison.warnings)
    lines.append(_save_status(save_location, save_requested))
    return "\n".join(lines)
