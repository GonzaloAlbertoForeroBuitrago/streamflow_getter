"""Reproducible, local RouteLink source registration for NWM 3.0 and 3.1.

This module registers user-obtained RouteLink files without a national USGS
inventory. The scientific resolver owns CSV/NetCDF parsing and ID selection;
this module only creates a moveable checksum-pinned input manifest.

Source pages (do not imply a specific local file has been authenticated):
NWM 3.0.17: https://www.hydroshare.org/resource/1fe9975004ce4b5097d41939afa14f84/
NWM 3.1.6:  https://www.hydroshare.org/resource/7829f98541134532b1b35f19d3d883bf/
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

SOURCES_SCHEMA = "streamflow_getter.routelink_sources.v1"
SOURCE_PAGES = {
    "3.0": "https://www.hydroshare.org/resource/1fe9975004ce4b5097d41939afa14f84/",
    "3.1": "https://www.hydroshare.org/resource/7829f98541134532b1b35f19d3d883bf/",
}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _inside(path: Path, directory: Path) -> Path:
    """Require data beside/under the manifest, so it can move as one folder."""
    try:
        return path.relative_to(directory)
    except ValueError as exc:
        raise ValueError(
            f"RouteLink {path} is outside {directory}; copy it into that "
            "directory first so the manifest can use portable relative paths."
        ) from exc


def build_sources_manifest(
    route30: str | Path,
    route31: str | Path,
    destination: str | Path,
) -> Path:
    """Validate two native networks, then exclusively write a portable manifest.

    Existing sources and manifests are never modified. Checksums authenticate
    repeat reads of the *same* local bytes; they do NOT authenticate publishers
    or establish hydrologic equivalence between the two networks.
    """
    from streamflow_getter.versioned_routelink import (
        RouteLinkSource,
        VersionedRouteLinkResolver,
    )

    target = Path(destination).expanduser().resolve(strict=False)
    root = target.parent.resolve(strict=True)
    sources = {
        "3.0": Path(route30).expanduser().resolve(strict=True),
        "3.1": Path(route31).expanduser().resolve(strict=True),
    }
    if target.exists() or target.is_symlink():
        raise FileExistsError(
            f"Refusing to overwrite existing RouteLink manifest: {target}"
        )
    for version, path in sources.items():
        if not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f"RouteLink {version} is not a non-empty file: {path}")
        _inside(path, root)
    if sources["3.0"] == sources["3.1"]:
        raise ValueError("NWM 3.0 and 3.1 must refer to distinct source files")

    digests = {version: _sha256(path) for version, path in sources.items()}
    if digests["3.0"] == digests["3.1"]:
        raise ValueError("RouteLink source digests are identical across versions")

    # Reuse the package's existing, validated parser and per-source provenance.
    resolver = VersionedRouteLinkResolver(
        [
            RouteLinkSource(version, sources[version], digests[version])
            for version in sources
        ]
    )
    declarations = {}
    for label, version in (("route30", "3.0"), ("route31", "3.1")):
        path = sources[version]
        provenance = resolver.provenance[version]
        declarations[label] = {
            "expected_network_version": version,
            "path": _inside(path, root).as_posix(),
            "file_integrity": {
                "algorithm": "sha256",
                "sha256": digests[version],
                "size_bytes": path.stat().st_size,
            },
            "embedded_network_version": provenance["embedded_network_version"],
            "network_version_evidence": provenance["network_version_evidence"],
            "mapped_gages": provenance["mapped_gages"],
            "ambiguous_gages": provenance["ambiguous_gages"],
            "source_page_for_manual_verification": SOURCE_PAGES[version],
        }
    content = {
        "schema": SOURCES_SCHEMA,
        "created_at_utc": datetime.now(UTC).isoformat(),
        "sources": declarations,
        "scientific_warning": (
            "This registers two user-provided local RouteLink files. Release labels "
            "without embedded metadata are user-declared, not independently proven. "
            "Matching NWM/RouteLink release labels do not validate geometry or "
            "hydrologic equivalence; cross-version reaches remain provisional."
        ),
    }
    # Publish a complete manifest atomically and exclusively. A failed or
    # interrupted write must not leave a corrupted source manifest behind.
    fd, name = tempfile.mkstemp(prefix=".routelink-", suffix=".tmp", dir=root)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(content, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.link(temporary, target)  # Fails closed if another process created it.
    finally:
        temporary.unlink(missing_ok=True)
    return target


def validate_sources_manifest(manifest: str | Path) -> dict[str, dict]:
    """Revalidate each registered input using the existing scientific resolver."""
    from streamflow_getter.versioned_routelink import VersionedRouteLinkResolver

    resolver = VersionedRouteLinkResolver.from_audit_manifest(manifest)
    return dict(resolver.provenance)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("sources", help="Print official RouteLink version pages")
    build = commands.add_parser(
        "manifest", help="Pin two user-obtained RouteLink sources"
    )
    build.add_argument("--route30", required=True, type=Path)
    build.add_argument("--route31", required=True, type=Path)
    build.add_argument("--out", required=True, type=Path)
    check = commands.add_parser(
        "check", help="Check local RouteLink source bytes and versions"
    )
    check.add_argument("--manifest", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command == "sources":
        for version, url in SOURCE_PAGES.items():
            print(f"NWM RouteLink {version}: {url}")
        print("Select the official CONUS TAR/CSV/NetCDF file for each exact release.")
        return 0
    if args.command == "manifest":
        path = build_sources_manifest(args.route30, args.route31, args.out)
        print(f"MANIFEST: {path}")
        print("Release evidence and source hashes recorded; geometry NOT verified.")
        return 0
    data = validate_sources_manifest(args.manifest)
    for version, provenance in sorted(data.items()):
        print(
            f"PASS: RouteLink {version}: {provenance['mapped_gages']} mapped gages; "
            f"version evidence={provenance['network_version_evidence']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
