"""Offline tests for E1 benchmark streaming/checksum safety (no remote access)."""

import hashlib
import importlib.util
import io
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "benchmarks/nwm_bulk_e1_repeated.py"
spec = importlib.util.spec_from_file_location("nwm_bulk_e1_repeated", SCRIPT)
benchmark = importlib.util.module_from_spec(spec)
spec.loader.exec_module(benchmark)


def digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def test_schedule_alternates_method_order():
    assert benchmark.trial_schedule(3) == [
        (1, "urllib"), (1, "fsspec"),
        (2, "fsspec"), (2, "urllib"),
        (3, "urllib"), (3, "fsspec"),
    ]


def test_schedule_rejects_zero():
    with pytest.raises(ValueError, match="positive"):
        benchmark.trial_schedule(0)


def test_verified_stream_removes_temp(tmp_path):
    body = b"some data" * 500
    count, actual = benchmark.stream_verified(io.BytesIO(body), tmp_path, len(body), digest(body))
    assert count == len(body)
    assert actual == digest(body)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "body,expected_bytes,expected_hash,error",
    [
        (b"a", 2, digest(b"a"), "Incomplete"),
        (b"abc", 2, digest(b"abc"), "exceeds expected"),
        (b"abc", 3, digest(b"abd"), "SHA-256"),
    ],
)
def test_truncated_oversized_or_corrupt_source_removed(
    tmp_path, body, expected_bytes, expected_hash, error
):
    with pytest.raises(ValueError, match=error):
        benchmark.stream_verified(
            io.BytesIO(body), tmp_path, expected_bytes, expected_hash
        )
    assert list(tmp_path.iterdir()) == []


def test_stream_fails_cleanly_if_read_raises(tmp_path):
    class FailingStream:
        def read(self, _):
            raise OSError("unexpected disconnect")

    with pytest.raises(OSError, match="disconnect"):
        benchmark.stream_verified(FailingStream(), tmp_path, 7, digest(b"abc"))
    assert list(tmp_path.iterdir()) == []


def test_sha256_file(tmp_path):
    path = tmp_path / "fixture.bin"
    path.write_bytes(b"sample")
    assert benchmark.sha256_file(path) == digest(b"sample")
