"""Offline G2/E1 atomic-publication reference implementation.

This file tests an acquisition contract only. It does not make HTTP requests,
replace Streamflow Getters' existing readers, or select a production backend.

A complete, checksum-verified temporary file becomes visible at `destination`
via a same-directory, no-clobber hard link. An interrupted/bad stream can never
publish a new destination; existing files are never overwritten. POSIX/macOS
local filesystems are assumed for this experiment.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import tempfile
from typing import BinaryIO

BLOCK_BYTES = 1 << 20


@dataclass(frozen=True)
class PublicationReceipt:
    disposition: str  # published or reused
    destination: Path
    bytes: int
    sha256: str


def sha256_file(path: Path, *, block_size: int = BLOCK_BYTES) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(block_size), b""):
            digest.update(block)
    return digest.hexdigest()


def _verify_existing(destination: Path, expected_size: int, expected_hash: str) -> bool:
    if destination.is_symlink():
        raise FileExistsError(f"Refusing to follow an existing destination symlink: {destination}")
    if not destination.exists():
        return False
    if not destination.is_file():
        raise FileExistsError(f"Destination exists but is not a regular file: {destination}")
    if destination.stat().st_size != expected_size or sha256_file(destination) != expected_hash:
        raise FileExistsError(f"Destination exists but fails expected size/SHA-256: {destination}")
    return True


def atomic_publish_verified(
    remote_stream: BinaryIO,
    destination: Path,
    *,
    expected_size: int,
    expected_sha256: str,
    block_size: int = BLOCK_BYTES,
) -> PublicationReceipt:
    """Publish exact downloaded bytes or leave the existing destination intact.

    The caller owns remote_stream and must close it. No network access occurs
    here. The source's generation/ETag must be verified separately at the HTTP
    layer; a checksum only proves equivalence to the provided expected hash.

    On success, the complete file is linked into place without clobbering.
    On errors, every temporary file is removed and the destination stays absent
    (or remains unchanged if it existed beforehand).
    """
    if isinstance(expected_size, bool) or not isinstance(expected_size, int) or expected_size <= 0:
        raise ValueError("expected_size must be a positive integer")
    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ValueError("expected_sha256 must be a lowercase 64-digit hex digest")
    if isinstance(block_size, bool) or not isinstance(block_size, int) or block_size <= 0:
        raise ValueError("block_size must be a positive integer")

    destination = Path(destination)
    if _verify_existing(destination, expected_size, expected_sha256):
        return PublicationReceipt("reused", destination, expected_size, expected_sha256)

    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".partial", dir=destination.parent
    )
    temp_path = Path(temp_name)
    received = 0
    digest = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as output:
            while True:
                block = remote_stream.read(block_size)
                if block == b"":
                    break
                if not isinstance(block, (bytes, bytearray, memoryview)):
                    raise TypeError("download stream must yield bytes")
                received += len(block)
                if received > expected_size:
                    raise ValueError("Source response exceeds expected file size")
                output.write(block)
                digest.update(block)
            output.flush()
            os.fsync(output.fileno())

        if received != expected_size:
            raise ValueError(f"Incomplete source response: {received} != {expected_size}")
        if digest.hexdigest() != expected_sha256:
            raise ValueError("Source response SHA-256 differs from expected digest")

        try:
            os.link(temp_path, destination)
        except FileExistsError:
            # Concurrent publisher won the race: accept only if its content is
            # identical to our verified expected bytes. Never overwrite it.
            if _verify_existing(destination, expected_size, expected_sha256):
                return PublicationReceipt("reused", destination, received, expected_sha256)
            raise

        return PublicationReceipt("published", destination, received, expected_sha256)
    finally:
        temp_path.unlink(missing_ok=True)
