"""G6b cross-process publication and crash-state characterization.

All tests use tiny synthetic payloads and isolated tmp_path directories.
No real NWM network, no changes to scientific data, no background services.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from streamflow_getter import nwm_bulk as bulk
from streamflow_getter import nwm_bulk_store as store
from streamflow_getter.operational_nwm import ForecastConfig


WORKER = r'''
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import time

mode = sys.argv[1]
root = Path(sys.argv[2])

if mode in ("native-race", "native-crash"):
    from streamflow_getter import nwm_bulk as bulk
    from streamflow_getter.operational_nwm import ForecastConfig
    payload = b"G6b tiny synthetic complete-source bytes"
    class Response(io.BytesIO):
        status = 200
        def __init__(self):
            super().__init__(payload)
            self.headers = {
                "Content-Length": str(len(payload)),
                "x-goog-generation": "G6b-synthetic",
                "ETag": '"G6b"',
            }
    def fake_urlopen(request, timeout):
        if mode == "native-race":
            ready = root.parent / ("ready-" + str(os.getpid()))
            ready.write_text("ready")
            deadline = time.monotonic() + 15
            while len(list(root.parent.glob("ready-*"))) < 2:
                if time.monotonic() > deadline:
                    raise TimeoutError("G6b race synchronization timed out")
                time.sleep(0.005)
        return Response()
    bulk.urlopen = fake_urlopen
    bulk._validate_native_source = lambda path, source: {"synthetic": True}
    if mode == "native-crash":
        original_link = bulk.os.link
        def inject_crash(src, dst, *args, **kwargs):
            if str(dst).endswith(".manifest.json"):
                os._exit(37)
            return original_link(src, dst, *args, **kwargs)
        bulk.os.link = inject_crash
    cfg = ForecastConfig(date="2026-04-19", cycle=0, product="short_range")
    try:
        receipt = bulk.stage_native_bulk_lead(cfg, 1, root,
            expected_sha256=hashlib.sha256(payload).hexdigest())
        print("RESULT=" + receipt.disposition, flush=True)
    except FileExistsError:
        print("RESULT=collision", flush=True)
    except BaseException as exc:
        print("ERROR=" + type(exc).__name__ + ":" + str(exc), flush=True)
        sys.exit(3)

elif mode == "cycle-race":
    from streamflow_getter import nwm_bulk_cycle as cycle
    root.mkdir(parents=True, exist_ok=True)
    marker = root.parent / ("cycle-ready-" + str(os.getpid()))
    marker.write_text("ready")
    deadline = time.monotonic() + 15
    while len(list(root.parent.glob("cycle-ready-*"))) < 2:
        if time.monotonic() > deadline:
            raise TimeoutError("G6b cycle barrier timed out")
        time.sleep(0.005)
    target = root / "cycle_f001_f002.manifest.json"
    payload = {"status": "VERIFIED", "synthetic_pid": os.getpid()}
    try:
        outcome = cycle._write_manifest_exclusive(target, payload)
        print("RESULT=" + outcome, flush=True)
    except FileExistsError:
        print("RESULT=collision", flush=True)

elif mode == "hold-lock":
    root.mkdir(parents=True, exist_ok=True)
    lock = root / "store.zarr.lock"
    fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.write(fd, b"g6b child owns this lock")
    os.close(fd)
    (root / "LOCK_READY").write_text("ready")
    deadline = time.monotonic() + 15
    try:
        while not (root / "RELEASE").exists():
            if time.monotonic() > deadline:
                raise TimeoutError("G6b lock holder timed out")
            time.sleep(0.005)
    finally:
        lock.unlink(missing_ok=True)
    print("RESULT=released", flush=True)
else:
    raise ValueError("unknown G6b worker mode")
'''


def _proc(mode: str, path: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", WORKER, mode, str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=os.environ.copy(),
    )


def _collect(process: subprocess.Popen, timeout: float = 25) -> tuple[int, str, str]:
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        pytest.fail("G6b child exceeded a bounded timeout")
    return process.returncode, stdout, stderr


def _terminate(*processes: subprocess.Popen) -> None:
    for process in processes:
        if process.poll() is None:
            process.kill()
        process.communicate()


def _wait_for_marker(marker: Path, proc: subprocess.Popen, timeout: float = 12) -> None:
    deadline = time.monotonic() + timeout
    while not marker.exists():
        if proc.poll() is not None:
            rc, out, err = _collect(proc)
            pytest.fail(f"Lock holder ended before marker: {rc} {out} {err}")
        if time.monotonic() > deadline:
            pytest.fail("Timed out waiting for lock-holder marker")
        time.sleep(0.01)


def _native_paths(root: Path) -> tuple[Path, Path]:
    config = ForecastConfig(date="2026-04-19", cycle=0, product="short_range")
    source = bulk.plan_native_bulk_leads(config, start_hour=1, end_hour=1)[0]
    return root / source.filename, root / (source.filename + ".manifest.json")


def test_two_real_processes_cannot_overwrite_native_source(tmp_path):
    directory = tmp_path / "native"
    p1 = _proc("native-race", directory)
    p2 = _proc("native-race", directory)
    try:
        results = [_collect(p1), _collect(p2)]
    finally:
        _terminate(p1, p2)
    assert all(rc == 0 for rc, out, err in results), results
    dispositions = [out.strip() for _, out, _ in results]
    assert sorted(dispositions) == ["RESULT=collision", "RESULT=published"]
    data, manifest = _native_paths(directory)
    payload = b"G6b tiny synthetic complete-source bytes"
    assert data.read_bytes() == payload
    record = json.loads(manifest.read_text())
    assert record["sha256"] == hashlib.sha256(payload).hexdigest()
    assert record["status"] == "VERIFIED"
    assert not list(directory.glob("*.part"))


def test_abrupt_process_termination_between_native_file_and_manifest_is_blocked(tmp_path, monkeypatch):
    directory = tmp_path / "native"
    crashed = _proc("native-crash", directory)
    try:
        rc, stdout, stderr = _collect(crashed)
    finally:
        _terminate(crashed)
    assert rc == 37, (rc, stdout, stderr)
    data, manifest = _native_paths(directory)
    payload = b"G6b tiny synthetic complete-source bytes"
    assert data.read_bytes() == payload
    assert not manifest.exists()
    config = ForecastConfig(date="2026-04-19", cycle=0, product="short_range")
    monkeypatch.setattr(bulk, "urlopen", lambda *a, **k: pytest.fail("HTTP must not occur for an orphan"))
    with pytest.raises(FileExistsError, match="incomplete"):
        bulk.stage_native_bulk_lead(config, 1, directory)
    assert data.read_bytes() == payload
    assert not manifest.exists()


def test_two_real_processes_cannot_clobber_cycle_manifest(tmp_path):
    directory = tmp_path / "cycle"
    p1 = _proc("cycle-race", directory)
    p2 = _proc("cycle-race", directory)
    try:
        results = [_collect(p1), _collect(p2)]
    finally:
        _terminate(p1, p2)
    assert all(rc == 0 for rc, out, err in results), results
    values = [out.strip() for _, out, _ in results]
    assert sorted(values) == ["RESULT=collision", "RESULT=published_cycle"]
    record = json.loads((directory / "cycle_f001_f002.manifest.json").read_text())
    assert record["status"] == "VERIFIED"
    assert isinstance(record["synthetic_pid"], int)


def test_existing_store_lock_held_by_another_process_is_not_removed(tmp_path, monkeypatch):
    directory = tmp_path / "hold"
    child = _proc("hold-lock", directory)
    try:
        ready = directory / "LOCK_READY"
        _wait_for_marker(ready, child)
        lock = directory / "store.zarr.lock"
        assert lock.is_file()
        contract = SimpleNamespace(raw_dtype="int32", feature_count=1)
        monkeypatch.setattr(store, "_load_cycle", lambda path: (None, None, [contract], None, None))
        with pytest.raises(FileExistsError):
            store.ingest_verified_native_cycle(
                tmp_path / "other-source" / "source_cycle.manifest.json", directory / "store.zarr"
            )
        assert lock.is_file(), "A nonowner must not delete another writer's lock"
        (directory / "RELEASE").write_text("ok")
        rc, stdout, stderr = _collect(child)
        assert rc == 0 and "RESULT=released" in stdout, (rc, stdout, stderr)
        assert not lock.exists()
    finally:
        _terminate(child)
