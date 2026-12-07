"""Execute the public notebook's local history examples without remote data.

The fixtures use real compressed Zarr objects and the package's real published
segment reader. Only the download examples use signature-checked stand-ins.
"""

from __future__ import annotations

import ast
import hashlib
import json
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import create_autospec

import numpy as np
import pandas as pd
import pytest
from numcodecs import Zstd
from test_nwm_retrospective_continuation_query import (
    _full_time_tiny_reference,
    _replace_object,
)
from test_nwm_retrospective_continuation_store import (
    tiny_segment_inputs as tiny_segment_inputs,
    tiny_segment_store as tiny_segment_store,
)

from streamflow_getter.nwm import retrospective_bulk as public
from streamflow_getter.nwm.retrospective_bulk import materialize


@pytest.fixture(scope="module")
def history_notebook_cells():
    path = (
        Path(__file__).resolve().parents[1]
        / "examples/streamflow_getter_package_demo.ipynb"
    )
    notebook = json.loads(path.read_text(encoding="utf-8"))
    return {
        cell["id"]: "".join(cell["source"])
        for cell in notebook["cells"]
        if cell["cell_type"] == "code"
    }


def _run(cells, identifier, namespace, *, settings=None):
    """Execute the actual cell with test values only for its visible settings."""
    tree = ast.parse(cells[identifier], filename=identifier)
    settings = settings or {}
    replaced = set()
    for statement in tree.body:
        if not isinstance(statement, ast.Assign):
            continue
        for target in statement.targets:
            if isinstance(target, ast.Name) and target.id in settings:
                statement.value = ast.Subscript(
                    value=ast.Name(id="_test_notebook_settings", ctx=ast.Load()),
                    slice=ast.Constant(target.id),
                    ctx=ast.Load(),
                )
                replaced.add(target.id)
    assert replaced == set(settings), (
        f"Unknown cell settings: {set(settings) - replaced}"
    )
    ast.fix_missing_locations(tree)
    namespace["_test_notebook_settings"] = settings
    try:
        exec(compile(tree, identifier, "exec"), namespace)
    finally:
        namespace.pop("_test_notebook_settings", None)


def _deny_network(*args, **kwargs):
    raise AssertionError("Local notebook cells must not access the network")


@pytest.fixture
def local_only(monkeypatch):
    import IPython.display
    from plotly.basedatatypes import BaseFigure

    monkeypatch.setattr(socket, "create_connection", _deny_network)
    monkeypatch.setattr(socket.socket, "connect", _deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", _deny_network)
    monkeypatch.setattr(IPython.display, "display", lambda *args, **kwargs: None)
    # Check the real Figure data without invoking a browser or display frontend.
    monkeypatch.setattr(BaseFigure, "show", lambda *args, **kwargs: None)


@pytest.fixture
def history_stores(tiny_segment_store, monkeypatch):
    segment = tiny_segment_store
    reference = _full_time_tiny_reference(segment, monkeypatch)
    layout = materialize._NWM30
    index = layout.time_blocks - 1
    key = f"streamflow/{index}.0"
    codec = Zstd(level=9)
    raw = np.frombuffer(codec.decode((reference / key).read_bytes()), dtype="<i4")
    raw = raw.reshape(layout.time_chunk, layout.reach_chunk).copy()
    end = layout.hours_in(index)
    # Reach181 has a valid zero, a missing value, and a nonzero raw value.
    raw[end - 3 : end, 2] = [0, -999900, 202]
    _replace_object(reference, index, key, codec.encode(raw.tobytes()))
    return SimpleNamespace(reference=reference, segment=segment)


def _snapshot(*roots):
    return {
        str(path): hashlib.sha256(path.read_bytes()).hexdigest()
        for root in roots
        for path in root.rglob("*")
        if path.is_file()
    }


def _paths(stores):
    return {
        "HISTORY_RETRO_STORE": stores.reference,
        "CONTINUATION_WORKSPACE": stores.segment.path.parent.parent,
        "CONTINUATION_STORES": (stores.segment.path,),
    }


def test_notebook_defaults_are_small_queries_and_do_not_install_packages(
    history_notebook_cells,
):
    for identifier, source in history_notebook_cells.items():
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"run", "check_call", "check_output", "system"}
            ):
                tokens = {
                    item.value
                    for argument in node.args
                    for item in ast.walk(argument)
                    if isinstance(item, ast.Constant) and isinstance(item.value, str)
                }
                installers = {"uv", "pip", "pip3", "conda", "micromamba"}
                assert not (tokens & installers and tokens & {"install", "sync"}), (
                    f"Cell {identifier} changes the Python environment"
                )

    for identifier, prefix in (
        ("retro-r4-query", "RETRO"),
        ("history-query", "HISTORY"),
    ):
        defaults = {}
        for node in ast.parse(history_notebook_cells[identifier]).body:
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        defaults[target.id] = node.value.value
        start = pd.Timestamp(defaults[f"{prefix}_START_UTC"])
        end = pd.Timestamp(defaults[f"{prefix}_END_EXCLUSIVE_UTC"])
        assert str(start.tz) == str(end.tz) == "UTC"
        assert pd.Timedelta(0) < end - start <= pd.Timedelta(days=28)
        assert type(defaults[f"{prefix}_REACH_ID"]) is int
        assert defaults[f"{prefix}_REACH_ID"] > 0


def test_history_download_examples_are_disabled_by_default(
    history_notebook_cells, tmp_path, monkeypatch, local_only
):
    calls = []

    def no_download(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("Default notebook setup must not prepare or download data")

    for name in (
        "prepare_retrospective_archive",
        "execute_retrospective_archive",
        "prepare_no_da_bridge",
        "execute_no_da_bridge",
    ):
        monkeypatch.setattr(public, name, no_download)
    monkeypatch.setenv("SG_WORK", str(tmp_path / "workspace"))
    closed = []
    namespace = {
        "retro_ds": SimpleNamespace(close=lambda: closed.append(True)),
        "retro_query": object(),
        "retro_series": object(),
        "retro_figure": object(),
    }
    _run(history_notebook_cells, "retro-r4-download", namespace)
    assert closed == [True]
    assert namespace["retro_ds"] is None
    assert namespace["retro_query"] is None
    assert namespace["retro_series"] is None
    assert namespace["retro_figure"] is None
    custom_reference = tmp_path / "a-different-workspace/retrospective.zarr"
    namespace["RETRO_STORE"] = custom_reference
    _run(history_notebook_cells, "history-download", namespace)
    assert namespace["RETRO_STORE"] == custom_reference
    assert namespace["HISTORY_RETRO_STORE"] != custom_reference
    assert namespace["DOWNLOAD_RETROSPECTIVE"] is False
    assert namespace["CHECK_NO_DA_SOURCES"] is False
    assert namespace["DOWNLOAD_NO_DA"] is False
    assert calls == []
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("tiny_segment_inputs", [24], indirect=True)
def test_local_retrospective_and_history_cells_preserve_values_and_provenance(
    history_notebook_cells, history_stores, local_only, monkeypatch
):
    stores = history_stores
    before = _snapshot(stores.reference, stores.segment.path)
    monkeypatch.setenv("SG_WORK", str(stores.segment.root))
    namespace = {}
    _run(
        history_notebook_cells,
        "retro-r4-download",
        namespace,
        settings={"RETRO_STORE": stores.reference},
    )
    _run(history_notebook_cells, "retro-r4-open", namespace)
    assert namespace["retro_ds"].sizes["feature_id"] == 5
    _run(
        history_notebook_cells,
        "retro-r4-query",
        namespace,
        settings={
            "RETRO_REACH_ID": 181,
            "RETRO_START_UTC": "2023-01-31T22:00:00Z",
            "RETRO_END_EXCLUSIVE_UTC": "2023-02-01T01:00:00Z",
        },
    )
    scale = np.float64(np.float32(0.01))
    expected_retro = np.array([0, np.nan, 202 * scale])
    retro_series = namespace["retro_series"]
    np.testing.assert_allclose(retro_series.to_numpy(), expected_retro, equal_nan=True)
    assert str(retro_series.index.tz) == "UTC"
    assert retro_series.index.tolist() == list(
        pd.date_range("2023-01-31T22:00:00Z", periods=3, freq="h")
    )
    namespace["RETRO_REACH_ID"] = 999999999
    _run(history_notebook_cells, "retro-r4-plot", namespace)
    figure = namespace["retro_figure"]
    assert len(figure.data) == 1
    np.testing.assert_allclose(figure.data[0].y, expected_retro, equal_nan=True)
    assert not figure.data[0].connectgaps
    assert "181" in figure.layout.title.text
    assert "UTC" in figure.layout.xaxis.title.text
    assert "m³/s" in figure.layout.yaxis.title.text

    _run(history_notebook_cells, "history-download", namespace, settings=_paths(stores))
    _run(
        history_notebook_cells,
        "history-query",
        namespace,
        settings={"HISTORY_REACH_ID": 181},
    )
    history = namespace["history_result"]
    series = namespace["history_series"]
    expected = np.r_[expected_retro[1:], stores.segment.expected_raw[:, 2] * scale]
    np.testing.assert_allclose(series.to_numpy(), expected, equal_nan=True)
    assert series.index.tolist() == list(
        pd.date_range("2023-01-31T23:00:00Z", periods=26, freq="h")
    )
    assert (
        history.source_kind.values.tolist()
        == ["retrospective"] * 2 + ["operational"] * 24
    )
    provenance = namespace["history_provenance"]
    pd.testing.assert_index_equal(provenance.index, series.index)
    assert (
        provenance["source_product"].tolist()
        == ["retrospective"] * 2 + ["analysis_assim_no_da"] * 24
    )
    assert provenance["nwm_version_literal"].tolist() == ["3.0"] * 2 + ["v2.2"] * 24
    assert (
        provenance["scheduled_operational_version"].tolist() == [""] * 2 + ["2.1"] * 24
    )
    references = pd.to_datetime(provenance["reference_time"], utc=True)
    assert references.iloc[:2].isna().all()
    assert references.iloc[2] == pd.Timestamp("2023-01-31T22:00:00Z")

    namespace["HISTORY_REACH_ID"] = 999999999
    _run(history_notebook_cells, "history-plot", namespace)
    history_figure = namespace["history_figure"]
    assert len(history_figure.data) == 2
    assert all(not trace.connectgaps for trace in history_figure.data)
    assert "181" in history_figure.layout.title.text
    assert "UTC" in history_figure.layout.xaxis.title.text
    assert "m³/s" in history_figure.layout.yaxis.title.text
    # Two source traces retain their original observations and missing values.
    plotted = np.concatenate(
        [np.asarray(trace.y, dtype=float) for trace in history_figure.data]
    )
    np.testing.assert_allclose(plotted, expected, equal_nan=True)
    assert _snapshot(stores.reference, stores.segment.path) == before
    namespace["retro_ds"].close()


@pytest.mark.parametrize("tiny_segment_inputs", [24], indirect=True)
def test_failed_notebook_queries_cannot_plot_a_previous_selection(
    history_notebook_cells, history_stores, local_only
):
    stores = history_stores
    namespace = {
        "RETRO_STORE": stores.reference,
    }
    _run(history_notebook_cells, "retro-r4-open", namespace)
    namespace.update(retro_query=object(), retro_series=object())
    with pytest.raises((KeyError, ValueError)):
        _run(
            history_notebook_cells,
            "retro-r4-query",
            namespace,
            settings={"RETRO_REACH_ID": 999999999},
        )
    assert namespace["retro_query"] is None
    assert namespace["retro_series"] is None
    with pytest.raises(RuntimeError):
        _run(history_notebook_cells, "retro-r4-plot", namespace)

    _run(history_notebook_cells, "history-download", namespace, settings=_paths(stores))
    namespace.update(
        history_result=object(),
        history_series=object(),
        history_provenance=object(),
    )
    with pytest.raises((KeyError, ValueError)):
        _run(
            history_notebook_cells,
            "history-query",
            namespace,
            settings={"HISTORY_REACH_ID": 999999999},
        )
    assert namespace["history_result"] is None
    assert namespace["history_series"] is None
    assert namespace["history_provenance"] is None
    with pytest.raises(RuntimeError):
        _run(history_notebook_cells, "history-plot", namespace)

    previous = namespace["retro_ds"]
    closed = []
    namespace["retro_ds"] = SimpleNamespace(close=lambda: closed.append(True))
    namespace["RETRO_STORE"] = stores.reference.with_name("missing.zarr")
    with pytest.raises(FileNotFoundError):
        _run(history_notebook_cells, "retro-r4-open", namespace)
    assert closed == [True]
    assert namespace["retro_ds"] is None
    assert namespace["retro_query"] is None
    assert namespace["retro_series"] is None
    previous.close()


@pytest.mark.parametrize(
    ("check_sources", "download"), [(True, False), (False, True), (True, True)]
)
def test_no_da_download_wiring_requires_explicit_execution(
    history_notebook_cells, tmp_path, monkeypatch, local_only, check_sources, download
):
    segment_path = tmp_path / "continuation/segments/bridge.zarr"
    prepared = SimpleNamespace(
        total_source_bytes=225 * 1024**2,
        required_free_bytes=10 * 1024**3,
        available_free_bytes=20 * 1024**3,
        segment_path=segment_path,
        segment=public.plan_no_da_continuation(
            "2023-02-01T01:00:00Z", "2023-02-02T01:00:00Z"
        ).segments[0],
        snapshots=tuple(range(24)),
    )
    completed = SimpleNamespace(
        receipt=SimpleNamespace(path=segment_path, disposition="published_segment"),
        downloaded_sources=24,
        reused_sources=0,
    )
    prepare = create_autospec(public.prepare_no_da_bridge, return_value=prepared)
    execute = create_autospec(public.execute_no_da_bridge, return_value=completed)
    monkeypatch.setattr(public, "prepare_no_da_bridge", prepare)
    monkeypatch.setattr(public, "execute_no_da_bridge", execute)
    monkeypatch.setenv("SG_WORK", str(tmp_path))
    namespace = {}
    _run(
        history_notebook_cells,
        "history-download",
        namespace,
        settings={"CHECK_NO_DA_SOURCES": check_sources, "DOWNLOAD_NO_DA": download},
    )
    prepare.assert_called_once()
    assert prepare.call_args.args == (
        namespace["HISTORY_RETRO_STORE"],
        namespace["CONTINUATION_WORKSPACE"],
    )
    assert isinstance(prepare.call_args.kwargs["limits"], public.NoDABridgeLimits)
    if download:
        execute.assert_called_once()
        assert execute.call_args.args == (prepared,)
    else:
        execute.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_retrospective_download_uses_the_prepared_archive_plan(
    history_notebook_cells, tmp_path, monkeypatch, local_only
):
    import s3fs

    prepared = SimpleNamespace(
        remaining_source_bytes=1024**3,
        required_free_bytes=2 * 1024**3,
    )
    completed = SimpleNamespace(
        status=SimpleNamespace(
            completed_blocks=574,
            required_blocks=574,
            published=True,
            output_path=tmp_path / "complete.zarr",
        ),
        stop_reason="ARCHIVE_PUBLISHED",
    )
    source = object()
    filesystem = create_autospec(s3fs.S3FileSystem, return_value=source)
    prepare = create_autospec(
        public.prepare_retrospective_archive, return_value=prepared
    )
    execute = create_autospec(
        public.execute_retrospective_archive, return_value=completed
    )
    monkeypatch.setattr(s3fs, "S3FileSystem", filesystem)
    monkeypatch.setattr(public, "prepare_retrospective_archive", prepare)
    monkeypatch.setattr(public, "execute_retrospective_archive", execute)
    monkeypatch.setenv("SG_WORK", str(tmp_path))
    namespace = {}
    _run(
        history_notebook_cells,
        "retro-r4-download",
        namespace,
        settings={"DOWNLOAD_RETROSPECTIVE": True},
    )
    prepare.assert_called_once()
    assert prepare.call_args.args == (
        source,
        namespace["RETRO_ROOT"] / "blocks",
        namespace["RETRO_ROOT"] / "global",
    )
    assert isinstance(prepare.call_args.kwargs["limits"], public.ArchiveLimits)
    execute.assert_called_once()
    assert execute.call_args.args == (source, prepared)
    assert execute.call_args.kwargs["finalize"] is True
    assert not list(tmp_path.iterdir())
