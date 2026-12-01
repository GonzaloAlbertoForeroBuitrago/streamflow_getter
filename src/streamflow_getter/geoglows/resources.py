"""Safe preparation of GEOGLOWS V2 regional map inputs.

Stream network GeoPackages are public external data, not Python package
assets. This adapter retains the original source file and builds a compact
local topology index; it does not change or infer river IDs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from time import monotonic
from datetime import datetime, UTC
from pathlib import Path, PurePosixPath
from collections.abc import Sequence

TOPOLOGY_REQUIRED = ("LINKNO", "DSLINKNO", "DSContArea")
TOPOLOGY_OPTIONAL = ("USContArea", "LengthGeodesicMeters", "VPUCode")
SOURCE_BUCKET = "geoglows-v2"
SOURCE_PREFIX = "hydrography"
SOURCE_CATALOG = "https://training.geoglows.org/rfs/datasets/catalog/"


def vpu_code(value: int | str) -> str:
    """Validate and normalize three-digit GEOGLOWS regional VPU codes."""
    if isinstance(value, bool):
        raise ValueError("VPU must be a three-digit numeric code")
    text = str(value)
    if not re.fullmatch(r"[0-9]{3}", text):
        raise ValueError(f"Invalid GEOGLOWS VPU code: {value!r}; use e.g. 715")
    return text


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(2**20), b""):
            digest.update(block)
    return digest.hexdigest()


def _read_stream_attributes(path: Path):
    """Read attribute columns only, never materialize heavy line geometries."""
    import pyogrio

    info = pyogrio.read_info(path)
    fields = set(info["fields"])
    missing = set(TOPOLOGY_REQUIRED) - fields
    if missing:
        raise ValueError(
            f"GEOGLOWS GeoPackage missing topology fields: {sorted(missing)}"
        )
    columns = [
        name for name in (*TOPOLOGY_REQUIRED, *TOPOLOGY_OPTIONAL) if name in fields
    ]
    frame = pyogrio.read_dataframe(path, columns=columns, read_geometry=False)
    if frame.empty:
        raise ValueError(f"GEOGLOWS network contains no river records: {path}")
    # Leverage the existing scientific topology validator instead of copying it.
    from streamflow_getter.geoglows.topology import GeoglowsTopology

    GeoglowsTopology(frame, source=str(path))
    return frame[columns]


def _validated_geopackage_source(geometry_file: str | Path) -> tuple[Path, str]:
    """Validate the native regional GeoPackage without opening network data."""
    source = Path(geometry_file).expanduser().resolve()
    match = re.fullmatch(r"streams_([0-9]{3})\.gpkg", source.name)
    if match is None:
        raise ValueError("Expected a GEOGLOWS streams_XXX.gpkg GeoPackage")
    if not source.is_file():
        raise FileNotFoundError(f"GEOGLOWS GeoPackage is missing: {source}")
    if source.stat().st_size <= 0:
        raise ValueError(f"GEOGLOWS GeoPackage is empty: {source}")
    return source, match.group(1)


def prepare_topology_index(
    geometry_file: str | Path,
    *,
    destination: str | Path | None = None,
) -> Path:
    """Create a topology-only Parquet once from the official streams_VPU GPKG.

    Existing output is never overwritten automatically. The GeoPackage and
    the topology have the same LINKNO identities and m² DSContArea units.
    """
    source, region = _validated_geopackage_source(geometry_file)

    target = (
        Path(destination).expanduser().resolve()
        if destination is not None
        else source.with_name(f"streams_{region}_topology.parquet")
    )
    if target.is_symlink():
        raise FileExistsError(f"Refusing to follow a topology output symlink: {target}")
    if target.exists():
        # The existing topology's schema is checked by the scientific reader.
        from streamflow_getter.geoglows.topology import GeoglowsTopology

        GeoglowsTopology.from_parquet(target)
        return target

    frame = _read_stream_attributes(source)
    if "VPUCode" in frame:
        import pandas as pd

        codes = pd.to_numeric(frame["VPUCode"], errors="coerce")
        if codes.isna().any() or not codes.eq(int(region)).all():
            raise ValueError(
                f"VPUCode does not match streams_{region}.gpkg; "
                "do not mix network regions"
            )
    # Ensure a compact normalized table without changing identifiers or areas.
    size = source.stat().st_size
    digest = _sha256(source)
    source_metadata = {
        "schema": "streamflow_getter.geoglows_topology_source.v1",
        "source_file": str(source),
        "source_sha256": digest,
        "source_size_bytes": size,
        "vpu": region,
        "row_count": len(frame),
        "columns": list(frame.columns),
        "area_units": "m2",
        "dataset": "GEOGLOWS RFS V2 stream hydrography",
        "dataset_catalog": SOURCE_CATALOG,
        "created_utc": datetime.now(UTC).isoformat(),
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    manifest = target.with_suffix(target.suffix + ".source.json")
    if manifest.exists():
        raise FileExistsError(
            f"Refusing to replace an existing provenance record: {manifest}"
        )
    fd, name = tempfile.mkstemp(
        prefix=f".{target.stem}-", suffix=".parquet", dir=target.parent
    )
    os.close(fd)
    temporary = Path(name)
    meta_fd, meta_name = tempfile.mkstemp(
        prefix=f".{target.stem}-", suffix=".json", dir=target.parent
    )
    temporary_manifest = Path(meta_name)
    try:
        frame.to_parquet(temporary, index=False)
        # Verify the serialized result before publishing it.
        from streamflow_getter.geoglows.topology import GeoglowsTopology

        GeoglowsTopology.from_parquet(temporary)
        with os.fdopen(meta_fd, "w", encoding="utf-8") as handle:
            json.dump(source_metadata, handle, indent=2)
            handle.write("\n")
        # Hard links provide exclusive publication without replacement on a
        # race between two notebook sessions using the same destination.
        os.link(temporary, target)
        try:
            os.link(temporary_manifest, manifest)
        except Exception:
            target.unlink()
            raise
        return target
    finally:
        temporary.unlink(missing_ok=True)
        temporary_manifest.unlink(missing_ok=True)


def _validated_remote_path(uri: str, *, vpu: int | str) -> str:
    """Require a user-reviewed official GEOGLOWS S3 path for this VPU."""
    region = vpu_code(vpu)
    prefix = f"s3://{SOURCE_BUCKET}/{SOURCE_PREFIX}/"
    if not isinstance(uri, str) or not uri.startswith(prefix):
        raise ValueError(f"Source must be in {prefix} (see {SOURCE_CATALOG})")
    key = uri.removeprefix("s3://")
    parts = PurePosixPath(key).parts
    if ".." in parts or "." in parts or parts[-1] != f"streams_{region}.gpkg":
        raise ValueError(f"Source must end in streams_{region}.gpkg without traversal")
    return key


def discover_streams_geopackage(vpu: int | str = 715, *, filesystem=None) -> str:
    """Locate the exact official S3 key without assuming GEOGLOWS folder layout.

    Discovery is read-only, and a non-unique result is rejected rather than
    choosing an arbitrary upload or a network version by accident.
    """
    region = vpu_code(vpu)
    if filesystem is None:
        import s3fs

        filesystem = s3fs.S3FileSystem(anon=True)
    prefix = f"{SOURCE_BUCKET}/{SOURCE_PREFIX}"
    matches = sorted(
        key
        for key in filesystem.find(prefix)
        if PurePosixPath(key).name == f"streams_{region}.gpkg"
    )
    if len(matches) != 1:
        raise LookupError(
            f"Expected exactly one streams_{region}.gpkg under s3://{prefix}; "
            f"found {len(matches)}. Review the catalog: {SOURCE_CATALOG}"
        )
    return f"s3://{matches[0]}"


def _download_progress_callback(total_bytes: int):
    """Report transfer progress without mixing it with machine-readable stdout."""
    from fsspec.callbacks import Callback

    last_count = -1
    last_time = float("-inf")

    def report(_size, count):
        nonlocal last_count, last_time
        now = monotonic()
        if count == last_count:
            return
        if count not in (0, total_bytes) and now - last_time < 2:
            return
        print(
            f"GEOGLOWS download: {count / 2**20:.1f} / "
            f"{total_bytes / 2**20:.1f} MiB ({100 * count / total_bytes:.1f}%)",
            file=sys.stderr,
            flush=True,
        )
        last_count, last_time = count, now

    callback = Callback(size=total_bytes, hooks={"stderr": report})
    callback.call()
    return callback


def download_streams_geopackage(
    source_uri: str,
    destination_dir: str | Path,
    *,
    vpu: int | str = 715,
    expected_sha256: str | None = None,
    progress: bool = False,
) -> Path:
    """Opt-in, atomic download from a user-reviewed official S3 object.

    The caller must supply the actual object key obtained from the public
    catalog. We deliberately do not guess a bucket subfolder, overwrite an
    existing file, or download the whole global hydrography dataset. Set
    ``progress=True`` for periodic byte counts on stderr.
    """
    region = vpu_code(vpu)
    key = _validated_remote_path(source_uri, vpu=region)
    destination = Path(destination_dir).expanduser().resolve()
    output = destination / f"streams_{region}.gpkg"
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"GEOGLOWS file already exists: {output}")
    if expected_sha256 is not None and not re.fullmatch(
        r"[0-9a-fA-F]{64}", expected_sha256
    ):
        raise ValueError("expected_sha256 must be a 64-character hex digest")

    import s3fs
    from fsspec.callbacks import Callback

    fs = s3fs.S3FileSystem(anon=True)
    remote = fs.info(key)
    declared = remote.get("size")
    if not isinstance(declared, int) or declared <= 0:
        raise RuntimeError(
            "S3 did not report a positive source size; cannot verify download"
        )
    destination.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(destination).free
    if free < int(declared * 1.10):
        raise OSError(
            f"Insufficient free disk space: need about {declared * 1.10 / 1e9:.2f} GB"
        )

    fd, name = tempfile.mkstemp(
        prefix=f".streams_{region}-", suffix=".gpkg", dir=destination
    )
    os.close(fd)
    temporary = Path(name)
    try:
        callback = _download_progress_callback(declared) if progress else Callback()
        # The public s3fs transfer streams a response in bounded chunks when
        # concurrency is one. Its default S3File read-ahead instead waits for
        # ~50 MiB before returning the first small read on slow connections.
        fs.get_file(key, str(temporary), callback=callback, max_concurrency=1)
        count = temporary.stat().st_size
        if count != declared:
            raise OSError(
                f"Truncated GEOGLOWS download: received {count}, expected {declared}"
            )
        checksum = _sha256(temporary)
        if expected_sha256 and checksum.lower() != expected_sha256.lower():
            raise OSError(
                "GEOGLOWS source SHA-256 does not match the requested checksum"
            )
        manifest = output.with_suffix(".gpkg.source.json")
        if manifest.exists():
            raise FileExistsError(f"Provenance record already exists: {manifest}")
        meta_fd, meta_name = tempfile.mkstemp(
            prefix=f".streams_{region}-", suffix=".json", dir=destination
        )
        temporary_manifest = Path(meta_name)
        try:
            with os.fdopen(meta_fd, "w", encoding="utf-8") as out:
                json.dump(
                    {
                        "source_uri": source_uri,
                        "bytes": count,
                        "sha256": checksum,
                        "source_etag": remote.get("ETag"),
                        "download_utc": datetime.now(UTC).isoformat(),
                    },
                    out,
                    indent=2,
                )
                out.write("\n")
            os.link(temporary, output)  # exclusive: never replace an existing dataset
            try:
                os.link(temporary_manifest, manifest)
            except Exception:
                output.unlink()
                raise
        finally:
            temporary_manifest.unlink(missing_ok=True)
        return output
    finally:
        temporary.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    discover = commands.add_parser(
        "discover", help="List the verified remote streams_VPU GeoPackage"
    )
    discover.add_argument("--vpu", default="715")
    fetch = commands.add_parser(
        "fetch", help="Download a reviewed official GEOGLOWS VPU GeoPackage"
    )
    fetch.add_argument("--vpu", default="715")
    fetch.add_argument("--source-uri", required=True)
    fetch.add_argument("--directory", required=True, type=Path)
    fetch.add_argument(
        "--sha256", help="Optional source-published SHA-256, if available"
    )
    fetch.add_argument(
        "--progress", action="store_true", help="Report download progress to stderr"
    )
    index = commands.add_parser(
        "index", help="Derive topology Parquet from streams_VPU.gpkg"
    )
    index.add_argument("--gpkg", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command == "discover":
        print(discover_streams_geopackage(args.vpu))
        return 0
    if args.command == "fetch":
        path = download_streams_geopackage(
            args.source_uri,
            args.directory,
            vpu=args.vpu,
            expected_sha256=args.sha256,
            progress=args.progress,
        )
    else:
        path = prepare_topology_index(args.gpkg)
    print(f"READY: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
