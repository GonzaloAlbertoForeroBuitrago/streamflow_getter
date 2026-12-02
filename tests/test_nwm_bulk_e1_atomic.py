"""Offline failure-injection tests for G2/E1 atomic file publication."""

import hashlib
import importlib.util
import io
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "benchmarks/nwm_bulk_e1_atomic.py"
spec = importlib.util.spec_from_file_location("nwm_bulk_e1_atomic", SCRIPT)
atomic = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = atomic
spec.loader.exec_module(atomic)


def sha(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def leftover_parts(folder: Path) -> list[Path]:
    return list(folder.glob("*.partial")) + list(folder.glob(".*.partial"))


def test_success_publishes_exact_bytes_and_leaves_no_temp(tmp_path):
    body = b"\x00\x01\xff" * 10_000
    target = tmp_path / "subdir" / "file.nc"
    result = atomic.atomic_publish_verified(
        io.BytesIO(body), target, expected_size=len(body),
        expected_sha256=sha(body), block_size=512,
    )
    assert result.disposition == "published"
    assert result.bytes == len(body)
    assert target.read_bytes() == body
    assert atomic.sha256_file(target) == sha(body)
    assert leftover_parts(target.parent) == []


def test_idempotent_reuse_never_reads_remote_stream(tmp_path):
    body = b"good file"
    target = tmp_path / "file.nc"
    target.write_bytes(body)

    class ForbiddenStream:
        def read(self, n):
            raise AssertionError("valid existing destination should be reused")

    result = atomic.atomic_publish_verified(
        ForbiddenStream(), target, expected_size=len(body), expected_sha256=sha(body)
    )
    assert result.disposition == "reused"
    assert target.read_bytes() == body
    assert leftover_parts(tmp_path) == []


@pytest.mark.parametrize(
    "body,declared,expected,error",
    [
        (b"abc", 4, sha(b"abcd"), "Incomplete"),
        (b"abcdef", 3, sha(b"abc"), "exceeds expected"),
        (b"abc", 3, sha(b"abd"), "SHA-256"),
    ],
)
def test_incomplete_oversized_or_corrupt_never_publishes(
    tmp_path, body, declared, expected, error
):
    target = tmp_path / "file.nc"
    with pytest.raises(ValueError, match=error):
        atomic.atomic_publish_verified(
            io.BytesIO(body), target, expected_size=declared,
            expected_sha256=expected, block_size=2,
        )
    assert not target.exists()
    assert leftover_parts(tmp_path) == []


def test_interrupted_stream_leaves_no_published_file(tmp_path):
    class DisconnectStream:
        calls = 0
        def read(self, n):
            self.calls += 1
            if self.calls == 1:
                return b"some partial bytes"
            raise ConnectionError("network disconnected")

    target = tmp_path / "file.nc"
    with pytest.raises(ConnectionError, match="disconnected"):
        atomic.atomic_publish_verified(
            DisconnectStream(), target, expected_size=100,
            expected_sha256=sha(b"expected complete"), block_size=1024,
        )
    assert not target.exists()
    assert leftover_parts(tmp_path) == []


def test_corrupt_existing_file_is_never_overwritten(tmp_path):
    target = tmp_path / "file.nc"
    target.write_bytes(b"wrong original")
    with pytest.raises(FileExistsError, match="fails expected"):
        atomic.atomic_publish_verified(
            io.BytesIO(b"correct"), target, expected_size=7,
            expected_sha256=sha(b"correct"),
        )
    assert target.read_bytes() == b"wrong original"
    assert leftover_parts(tmp_path) == []


def test_publication_failure_cleans_temp(tmp_path, monkeypatch):
    body = b"complete body"
    target = tmp_path / "file.nc"

    def refuse_link(src, dest):
        raise PermissionError("simulated publish permission failure")

    monkeypatch.setattr(atomic.os, "link", refuse_link)
    with pytest.raises(PermissionError, match="permission failure"):
        atomic.atomic_publish_verified(
            io.BytesIO(body), target, expected_size=len(body), expected_sha256=sha(body)
        )
    assert not target.exists()
    assert leftover_parts(tmp_path) == []


def test_concurrent_matching_publisher_is_reused(tmp_path, monkeypatch):
    body = b"same verified content"
    target = tmp_path / "file.nc"

    def concurrent_winner(src, dest):
        Path(dest).write_bytes(body)
        raise FileExistsError("won race")

    monkeypatch.setattr(atomic.os, "link", concurrent_winner)
    result = atomic.atomic_publish_verified(
        io.BytesIO(body), target, expected_size=len(body), expected_sha256=sha(body)
    )
    assert result.disposition == "reused"
    assert target.read_bytes() == body
    assert leftover_parts(tmp_path) == []


def test_concurrent_mismatch_fails_without_clobber(tmp_path, monkeypatch):
    body = b"verified"
    target = tmp_path / "file.nc"

    def concurrent_wrong(src, dest):
        Path(dest).write_bytes(b"other content")
        raise FileExistsError("won race")

    monkeypatch.setattr(atomic.os, "link", concurrent_wrong)
    with pytest.raises(FileExistsError):
        atomic.atomic_publish_verified(
            io.BytesIO(body), target, expected_size=len(body), expected_sha256=sha(body)
        )
    assert target.read_bytes() == b"other content"
    assert leftover_parts(tmp_path) == []


@pytest.mark.parametrize(
    "kwargs,error",
    [
        ({"expected_size": 0}, "expected_size"),
        ({"expected_size": True}, "expected_size"),
        ({"expected_sha256": "abc"}, "expected_sha256"),
        ({"block_size": 0}, "block_size"),
    ],
)
def test_invalid_contract_rejected_before_file_created(tmp_path, kwargs, error):
    body = b"one"
    target = tmp_path / "file.nc"
    arguments = dict(expected_size=len(body), expected_sha256=sha(body), block_size=1024)
    arguments.update(kwargs)
    with pytest.raises(ValueError, match=error):
        atomic.atomic_publish_verified(io.BytesIO(body), target, **arguments)
    assert not target.exists()
    assert leftover_parts(tmp_path) == []


def test_reject_symlink_destination(tmp_path):
    existing = tmp_path / "existing.txt"
    existing.write_bytes(b"correct")
    target = tmp_path / "file.nc"
    target.symlink_to(existing)
    with pytest.raises(FileExistsError, match="symlink"):
        atomic.atomic_publish_verified(
            io.BytesIO(b"correct"), target,
            expected_size=7, expected_sha256=sha(b"correct"),
        )
    assert existing.read_bytes() == b"correct"
