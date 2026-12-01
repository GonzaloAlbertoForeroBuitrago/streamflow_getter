"""Portable, read-only study setup checks for the Streamflow Getter example.

This module handles local configuration and resource paths only. It does not
resolve river reaches, fetch scientific data, or make hydrologic claims.
"""

from __future__ import annotations

import argparse
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from collections.abc import Mapping, Sequence

CONFIG_ENV = "STREAMFLOW_GETTER_CONFIG"
GEOGLOWS_DIR_ENV = "STREAMFLOW_GETTER_GEOGLOWS_DIR"


@dataclass(frozen=True, slots=True)
class ResourceStatus:
    """Availability of one locally configured study resource."""

    name: str
    path: Path | None
    present: bool
    required_for_core: bool
    guidance: str

    @property
    def label(self) -> str:
        return "READY" if self.present else "MISSING"


@dataclass(frozen=True, slots=True)
class StudyConfiguration:
    """A configuration loaded from the user's machine, never from Git."""

    file: Path
    settings: Mapping[str, Any]
    geoglows_dir: Path

    @classmethod
    def load(cls, file: str | Path | None = None) -> StudyConfiguration:
        """Find the configured file and normalize known path-valued keys."""
        location = locate_config_file(file)
        if not location.is_file():
            raise FileNotFoundError(
                f"Study configuration not found: {location}. "
                "See docs/NOTEBOOK_SETUP.md or run "
                "'python -m streamflow_getter.study_setup init --help'."
            )
        raw = json.loads(location.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Study configuration must be a JSON object")
        settings = dict(raw)
        for key in (
            "routelink",
            "routelink_3_0",
            "routelink_3_1",
            "routelink_audit_manifest",
            "hydrofabric",
            "workspace",
            "streamflow_repo",
            "troute_repo",
            "geoglows_data_dir",
        ):
            if settings.get(key):
                settings[key] = str(_local_path(settings[key], base=location.parent))
        specified_dir = settings.get("geoglows_data_dir") or os.getenv(GEOGLOWS_DIR_ENV)
        if specified_dir:
            geoglows_dir = _local_path(specified_dir, base=location.parent)
        else:
            legacy = Path.home() / "Documents/streamflow_getter_data/geoglows"
            geoglows_dir = legacy if legacy.is_dir() else _user_data_dir() / "geoglows"
        return cls(location, settings, geoglows_dir)

    def check(self, *, vpu: int | str | None = 715) -> tuple[ResourceStatus, ...]:
        """Report inputs, deferring regional map checks when the VPU is unknown."""
        from streamflow_getter.geoglows.resources import vpu_code

        region = vpu_code(vpu) if vpu is not None else None
        values = self.settings

        def status(name: str, value: Any, kind: str, required: bool, guidance: str):
            path = _local_path(value, base=self.file.parent) if value else None
            exists = (
                path.is_file() and path.stat().st_size > 0
                if kind == "file" and path
                else False
            )
            if kind == "dir":
                exists = path.is_dir() if path else False
            return ResourceStatus(name, path, exists, required, guidance)

        items = [
            status(
                "RouteLink",
                values.get("routelink"),
                "file",
                True,
                "Fetch the network inputs using troute-lab (docs/NOTEBOOK_SETUP.md).",
            ),
            status(
                "NWM Hydrofabric",
                values.get("hydrofabric"),
                "dir",
                True,
                "Prepare the NOAA NWM v3 hydrofabric through troute-lab.",
            ),
        ]
        if values.get("routelink_audit_manifest"):
            items.append(
                status(
                    "RouteLink audit/source manifest",
                    values["routelink_audit_manifest"],
                    "file",
                    True,
                    "Provide the audited release-matched manifest or remove this setting.",
                )
            )
        if region is None:
            return tuple(items)
        items.extend(
            (
                status(
                    f"GEOGLOWS VPU {region} streams",
                    self.geoglows_dir / f"streams_{region}.gpkg",
                    "file",
                    False,
                    "Download the official GEOGLOWS VPU GeoPackage; see setup guide.",
                ),
                status(
                    f"GEOGLOWS VPU {region} topology index",
                    self.geoglows_dir / f"streams_{region}_topology.parquet",
                    "file",
                    False,
                    "Derive the index from the official GeoPackage using "
                    "streamflow_getter.geoglows.resources.prepare_topology_index().",
                ),
            )
        )
        return tuple(items)

    def require_core(self, *, vpu: int | str | None = 715) -> None:
        """Fail before querying remote sources when core inputs are missing."""
        missing = [
            x for x in self.check(vpu=vpu) if x.required_for_core and not x.present
        ]
        if missing:
            details = "; ".join(f"{x.name}: {x.path or '(unset)'}" for x in missing)
            raise FileNotFoundError(
                f"Missing core study resources: {details}. See docs/NOTEBOOK_SETUP.md."
            )

    def summary(self, *, vpu: int | str | None = 715) -> str:
        """A human-readable status without displaying secrets or API keys."""
        lines = [f"Configuration: {self.file}"]
        for item in self.check(vpu=vpu):
            requirement = "required" if item.required_for_core else "optional map input"
            lines.append(
                f"{item.label:7} {item.name} ({requirement}): {item.path or '(not set)'}"
            )
            if not item.present:
                lines.append(f"        {item.guidance}")
        if vpu is None:
            lines.append(
                "GEOGLOWS regional map: determined from the selected river after retrieval."
            )
        return "\n".join(lines)


def _local_path(value: str | Path, *, base: Path) -> Path:
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = base / candidate
    return candidate.resolve(strict=False)


def _user_config_dir() -> Path:
    xdg = os.getenv("XDG_CONFIG_HOME")
    return Path(xdg).expanduser() if xdg else Path.home() / ".config"


def _user_data_dir() -> Path:
    xdg = os.getenv("XDG_DATA_HOME")
    return Path(xdg).expanduser() if xdg else Path.home() / ".local/share"


def locate_config_file(file: str | Path | None = None) -> Path:
    """Use explicit config, then env, then standard location, then legacy Mac."""
    selected = file if file is not None else os.getenv(CONFIG_ENV)
    if selected:
        return _local_path(selected, base=Path.cwd())
    standard = _user_config_dir() / "streamflow_getter" / "study.json"
    if standard.is_file():
        return standard
    legacy = (
        Path.home()
        / "Documents/streamflow_getter_guide_install/streamflow_getter_config.json"
    )
    return legacy if legacy.is_file() else standard


def write_study_configuration(
    file: str | Path,
    *,
    routelink: str | Path,
    hydrofabric: str | Path,
    workspace: str | Path,
    geoglows_dir: str | Path | None = None,
    routelink_audit_manifest: str | Path | None = None,
    relative_paths: bool = False,
) -> Path:
    """Create a new local JSON file; never replace an existing configuration."""
    location = _local_path(file, base=Path.cwd())
    route = _local_path(routelink, base=Path.cwd())
    hydro = _local_path(hydrofabric, base=Path.cwd())
    output = _local_path(workspace, base=Path.cwd())
    if not route.is_file():
        raise FileNotFoundError(f"RouteLink not found: {route}")
    if not hydro.is_dir():
        raise FileNotFoundError(f"Hydrofabric directory not found: {hydro}")
    settings: dict[str, str] = {
        "routelink": str(route),
        "hydrofabric": str(hydro),
        "workspace": str(output),
    }
    if geoglows_dir is not None:
        settings["geoglows_data_dir"] = str(_local_path(geoglows_dir, base=Path.cwd()))
    if routelink_audit_manifest is not None:
        audit = _local_path(routelink_audit_manifest, base=Path.cwd())
        if not audit.is_file():
            raise FileNotFoundError(f"RouteLink audit not found: {audit}")
        settings["routelink_audit_manifest"] = str(audit)
    if relative_paths:
        # Workspace layout: workspace/config/study.json plus sibling data folders.
        workspace_root = location.parent.parent.resolve(strict=False)
        for key in (
            "routelink",
            "hydrofabric",
            "workspace",
            "geoglows_data_dir",
            "routelink_audit_manifest",
        ):
            saved_path = settings.get(key)
            if saved_path is None:
                continue
            absolute_path = Path(saved_path).resolve(strict=False)
            if not absolute_path.is_relative_to(workspace_root):
                raise ValueError(
                    f"Portable configuration requires {key} inside {workspace_root}: "
                    f"{absolute_path}"
                )
            settings[key] = os.path.relpath(absolute_path, start=location.parent)

    location.parent.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    (output / "results").mkdir(exist_ok=True)
    (output / "reference_cache").mkdir(exist_ok=True)
    with location.open("x", encoding="utf-8") as stream:
        json.dump(settings, stream, indent=2)
        stream.write("\n")
    return location


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser(
        "init", help="Create a new local study JSON without overwriting"
    )
    init.add_argument("--config", required=True, type=Path)
    init.add_argument("--routelink", required=True, type=Path)
    init.add_argument("--hydrofabric", required=True, type=Path)
    init.add_argument("--workspace", required=True, type=Path)
    init.add_argument("--geoglows-dir", type=Path)
    init.add_argument(
        "--relative-paths", action="store_true",
        help="Write workspace-relative paths (config must be under workspace/config)",
    )
    init.add_argument(
        "--routelink-audit-manifest",
        "--routelink-sources-manifest",
        dest="routelink_audit_manifest",
        type=Path,
    )
    check = commands.add_parser("check", help="Check core and regional study inputs")
    check.add_argument("--config", type=Path)
    check.add_argument("--vpu", type=int, default=715)
    args = parser.parse_args(argv)
    if args.command == "init":
        file = write_study_configuration(
            args.config,
            routelink=args.routelink,
            hydrofabric=args.hydrofabric,
            workspace=args.workspace,
            geoglows_dir=args.geoglows_dir,
            routelink_audit_manifest=args.routelink_audit_manifest,
            relative_paths=args.relative_paths,
        )
        print(f"Created local study configuration: {file}")
        return 0
    configuration = StudyConfiguration.load(args.config)
    print(configuration.summary(vpu=args.vpu))
    try:
        configuration.require_core(vpu=args.vpu)
    except FileNotFoundError as exc:
        parser.exit(2, f"ERROR: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
