"""The bridge example distinguishes metadata preflight, acquisition and reading."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from streamflow_getter.nwm.retrospective_bulk.continuation_bridge import (
    BRIDGE_STORE_NAME,
    NoDABridgeLimits,
    _bridge_segment,
)


@pytest.fixture
def example():
    path = (
        Path(__file__).resolve().parents[1]
        / "examples/nwm_retrospective_no_da_bridge.py"
    )
    spec = importlib.util.spec_from_file_location("no_da_bridge_example", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_default_mode_does_not_execute_or_query(example, monkeypatch, tmp_path, capsys):
    root = tmp_path / "continuation"
    reference = tmp_path / "retrospective.zarr"
    prepared = SimpleNamespace(
        segment=_bridge_segment(),
        reference_feature_ids=[101, 179],
        snapshots=[object()] * 24,
        total_source_bytes=236140274,
        limits=NoDABridgeLimits(),
        required_free_bytes=10 * 1024**3,
        available_free_bytes=20 * 1024**3,
        segment_path=root / "segments" / BRIDGE_STORE_NAME,
    )
    monkeypatch.setattr(
        "sys.argv",
        ["bridge", "--retrospective-store", str(reference), "--workspace", str(root)],
    )
    monkeypatch.setattr(
        example, "prepare_no_da_bridge", lambda *args, **kwargs: prepared
    )
    monkeypatch.setattr(
        example,
        "execute_no_da_bridge",
        lambda *args, **kwargs: pytest.fail("acquisition"),
    )
    monkeypatch.setattr(
        example, "_verify_and_query", lambda *args, **kwargs: pytest.fail("query")
    )
    example.main()
    output = capsys.readouterr().out
    assert "NO_DA_MODE=PLAN_ONLY" in output
    assert "SOURCE_PAYLOAD_MIB=225.201" in output
    assert "STREAMFLOW_PAYLOAD_DOWNLOADS=0" in output
    assert not root.exists()


def test_verify_local_does_not_preflight_or_execute(
    example, monkeypatch, tmp_path, capsys
):
    root, reference = tmp_path / "continuation", tmp_path / "retrospective.zarr"
    observed = []
    monkeypatch.setattr(
        "sys.argv",
        [
            "bridge",
            "--retrospective-store",
            str(reference),
            "--workspace",
            str(root),
            "--verify-local",
        ],
    )
    monkeypatch.setattr(
        example,
        "prepare_no_da_bridge",
        lambda *args, **kwargs: pytest.fail("metadata request"),
    )
    monkeypatch.setattr(
        example,
        "execute_no_da_bridge",
        lambda *args, **kwargs: pytest.fail("acquisition"),
    )
    monkeypatch.setattr(
        example, "_verify_and_query", lambda *args: observed.append(args)
    )
    example.main()
    assert observed == [
        (reference, root / "segments" / BRIDGE_STORE_NAME, [101, 4289887])
    ]
    output = capsys.readouterr().out
    assert "NETWORK_REQUESTS=0" in output
    assert "ZARR_WRITES=0" in output


def test_acquisition_and_read_only_flags_cannot_be_combined(example, monkeypatch):
    monkeypatch.setattr(
        "sys.argv",
        [
            "bridge",
            "--retrospective-store",
            "/reference",
            "--workspace",
            "/continuation",
            "--execute",
            "--verify-local",
        ],
    )
    monkeypatch.setattr(
        example,
        "prepare_no_da_bridge",
        lambda *args, **kwargs: pytest.fail("metadata request"),
    )
    with pytest.raises(SystemExit) as error:
        example.main()
    assert error.value.code == 2
