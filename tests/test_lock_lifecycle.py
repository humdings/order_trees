"""Lock sidecars are removed with the document, and orphans can be pruned."""

from __future__ import annotations

import json
import multiprocessing
import os
import signal
import threading
import time
from pathlib import Path

import pytest

from order_trees import DirMap, FileMap, delete_document, prune_orphan_locks
from order_trees.errors import Gone
from order_trees.factory import order_book_for_directory
from order_trees.locking import FcntlLock, lock_path_for
from tests.mp_workers import (
    block_on_lock_then_mark,
    dirmap_delete,
    hold_lock,
    stress_deleter,
    stress_writer,
)


def _spawn():
    return multiprocessing.get_context("spawn")


def _wait_for(path: Path, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {path}")


def _wait_until_open(pid: int, path: Path, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    targets = {str(path)}
    try:
        targets.add(str(path.resolve()))
    except OSError:
        pass
    while time.monotonic() < deadline:
        fd_dir = Path(f"/proc/{pid}/fd")
        try:
            descriptors = list(fd_dir.iterdir())
        except FileNotFoundError:
            descriptors = []
        for descriptor in descriptors:
            try:
                link = os.readlink(descriptor)
            except OSError:
                continue
            plain = link.removesuffix(" (deleted)")
            if link in targets or plain in targets:
                return
        time.sleep(0.01)
    raise AssertionError(f"{path} was not opened by pid {pid}")


class _Alarm:
    def __init__(self, seconds: float) -> None:
        self._seconds = seconds
        self._previous = None

    def __enter__(self) -> "_Alarm":
        self._previous = signal.signal(signal.SIGALRM, self._raise)
        signal.setitimer(signal.ITIMER_REAL, self._seconds)
        return self

    def __exit__(self, *args: object) -> None:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, self._previous)

    @staticmethod
    def _raise(*_args: object) -> None:
        raise TimeoutError("timed out")


def _assert_no_orphan_sidecars(directory: Path) -> None:
    for entry in directory.iterdir():
        name = entry.name
        if entry.is_file() and name.endswith(".json") and not name.startswith("."):
            json.loads(entry.read_text())
        if name.startswith(".") and name.endswith(".json.lock"):
            data_name = name[1 : -len(".lock")]
            assert (directory / data_name).is_file(), name


def test_delete_removes_the_document_and_the_sidecar(tmp_path: Path) -> None:
    records = DirMap(tmp_path)
    records["a"] = {"label": "alpha", "count": 3}
    held = records["a"]
    sidecar = tmp_path / ".a.json.lock"
    assert sidecar.is_file()
    del records["a"]
    assert not (tmp_path / "a.json").exists()
    assert not sidecar.exists()
    assert "a" not in records
    assert list(records) == []
    assert records.get("a") is None
    assert held.document is None
    with pytest.raises(Gone):
        held["label"]
    with pytest.raises(Gone):
        held["label"] = "nope"
    records["a"] = {"label": "beta"}
    assert held["label"] == "beta"
    assert sidecar.is_file()
    assert json.loads((tmp_path / "a.json").read_text())["label"] == "beta"


def test_pop_batch_and_rollback_sidecar(tmp_path: Path) -> None:
    records = DirMap(tmp_path)
    records["a"] = {"label": "alpha", "count": 3}
    records["b"] = {"n": 1}
    popped = records.pop("a")
    assert popped == {"label": "alpha", "count": 3}
    assert not (tmp_path / "a.json").exists()
    assert not (tmp_path / ".a.json.lock").exists()
    assert (tmp_path / ".b.json.lock").is_file()

    with pytest.raises(RuntimeError):
        with records.batch():
            del records["b"]
            raise RuntimeError("stop")
    assert (tmp_path / "b.json").is_file()
    assert (tmp_path / ".b.json.lock").is_file()
    assert "b" in records

    with records.batch():
        del records["b"]
        records["c"] = {"n": 4}
        del records["c"]
    assert not (tmp_path / "b.json").exists()
    assert not (tmp_path / ".b.json.lock").exists()
    assert not (tmp_path / "c.json").exists()
    assert not (tmp_path / ".c.json.lock").exists()
    assert (tmp_path / ".order_trees.lock").is_file()
    assert list(records) == []


def test_filemap_remove_deletes_the_sidecar(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    mapping = FileMap(path)
    mapping.create({"label": "alpha"})
    sidecar = lock_path_for(path)
    assert sidecar.is_file()
    mapping.remove()
    assert not path.exists()
    assert not sidecar.exists()
    assert mapping.document is None
    with pytest.raises(Gone):
        mapping["label"]
    mapping.create({"label": "beta"})
    assert mapping["label"] == "beta"
    assert sidecar.is_file()


def test_external_rm_leaves_the_sidecar(tmp_path: Path) -> None:
    records = DirMap(tmp_path)
    records["a"] = {"label": "alpha"}
    (tmp_path / "a.json").unlink()
    assert (tmp_path / ".a.json.lock").is_file()
    assert "a" not in records
    with pytest.raises(KeyError):
        records["a"]


def test_delete_waits_while_another_process_holds_the_lock(tmp_path: Path) -> None:
    records = DirMap(tmp_path)
    records["a"] = {"label": "alpha", "count": 3}
    held = records["a"]
    sidecar = tmp_path / ".a.json.lock"
    ready = tmp_path / "ready"
    release = tmp_path / "release"
    started = tmp_path / "started"
    done = tmp_path / "done"
    holder = _spawn().Process(
        target=hold_lock, args=(str(sidecar), str(ready), str(release))
    )
    holder.start()
    try:
        _wait_for(ready)
        deleter = _spawn().Process(
            target=dirmap_delete,
            args=(str(tmp_path), "a", str(started), str(done)),
        )
        deleter.start()
        try:
            _wait_for(started)
            _wait_until_open(deleter.pid, sidecar)
            assert not done.exists()
            assert (tmp_path / "a.json").is_file()
            release.write_text("go")
            deleter.join(10)
        finally:
            if deleter.is_alive():
                deleter.kill()
                deleter.join(5)
        assert deleter.exitcode == 0
    finally:
        if not release.exists():
            release.write_text("go")
        holder.join(10)
    assert holder.exitcode == 0
    assert done.read_text() == "deleted"
    assert not (tmp_path / "a.json").exists()
    assert not sidecar.exists()
    assert "a" not in records
    assert held.document is None
    with pytest.raises(Gone):
        held["label"]


def test_waiter_locks_a_new_sidecar_after_unlink(tmp_path: Path) -> None:
    sidecar = tmp_path / ".a.json.lock"
    mark = tmp_path / "mark"
    lock = FcntlLock(sidecar)
    lock.acquire()
    proc = _spawn().Process(
        target=block_on_lock_then_mark, args=(str(sidecar), str(mark))
    )
    proc.start()
    try:
        _wait_until_open(proc.pid, sidecar)
        assert lock.unlink_while_held()
    finally:
        if lock._depth:
            lock.release()
        proc.join(10)
    assert proc.exitcode == 0
    assert mark.read_text() == "held"
    assert sidecar.is_file()


def test_writer_and_deleter_leave_no_orphan_sidecar(tmp_path: Path) -> None:
    records = DirMap(tmp_path)
    records["item"] = {"n": 0, "who": "seed"}
    cycles = 20
    writer = _spawn().Process(
        target=stress_writer, args=(str(tmp_path), "item", cycles)
    )
    deleter = _spawn().Process(
        target=stress_deleter, args=(str(tmp_path), "item", cycles)
    )
    writer.start()
    deleter.start()
    writer.join(30)
    deleter.join(30)
    assert writer.exitcode == 0
    assert deleter.exitcode == 0
    _assert_no_orphan_sidecars(tmp_path)
    if (tmp_path / "item.json").is_file():
        payload = json.loads((tmp_path / "item.json").read_text())
        assert payload["who"] == "writer"
        assert "item" in records
        assert records["item"]["who"] == "writer"
    else:
        assert "item" not in records
        assert not (tmp_path / ".item.json.lock").exists()


def test_prune_removes_free_orphans_and_skips_held_locks(tmp_path: Path) -> None:
    records = DirMap(tmp_path)
    records["held"] = {"n": 1}
    records["free"] = {"n": 2}
    with records.batch():
        records["live"] = {"n": 3}
    (tmp_path / "held.json").unlink()
    (tmp_path / "free.json").unlink()
    held_lock = tmp_path / ".held.json.lock"
    free_lock = tmp_path / ".free.json.lock"
    live_lock = tmp_path / ".live.json.lock"
    dir_lock = tmp_path / ".order_trees.lock"
    assert held_lock.is_file() and free_lock.is_file() and live_lock.is_file()
    assert dir_lock.is_file()
    ready = tmp_path / "ready"
    release = tmp_path / "release"
    holder = _spawn().Process(
        target=hold_lock, args=(str(held_lock), str(ready), str(release))
    )
    holder.start()
    box: dict[str, list[Path]] = {}

    def _prune() -> None:
        box["removed"] = prune_orphan_locks(tmp_path)

    try:
        _wait_for(ready)
        worker = threading.Thread(target=_prune)
        worker.start()
        worker.join(2)
        blocked = worker.is_alive()
        if blocked:
            release.write_text("go")
            worker.join(5)
        assert not blocked
        assert box["removed"] == [free_lock]
        assert held_lock.is_file()
        assert live_lock.is_file()
        assert (tmp_path / "live.json").is_file()
        assert dir_lock.is_file()
        assert records.prune_orphan_locks() == []
    finally:
        if not release.exists():
            release.write_text("go")
        holder.join(10)
    assert holder.exitcode == 0
    assert records.prune_orphan_locks() == [held_lock]
    assert not held_lock.exists()
    assert live_lock.is_file()
    assert dir_lock.is_file()


def test_prune_respects_a_custom_suffix(tmp_path: Path) -> None:
    (tmp_path / ".a.json.lock").write_text("")
    records = DirMap(tmp_path, suffix=".txt")
    records["item"] = {"n": 1}
    (tmp_path / "item.txt").unlink()
    assert records.prune_orphan_locks() == [tmp_path / ".item.txt.lock"]
    assert (tmp_path / ".a.json.lock").is_file()
    assert not (tmp_path / ".item.txt.lock").exists()


def test_prune_missing_directory_and_rejects_a_file(tmp_path: Path) -> None:
    assert prune_orphan_locks(tmp_path / "missing") == []
    path = tmp_path / "file"
    path.write_text("x")
    with pytest.raises(NotADirectoryError):
        prune_orphan_locks(path)
    with pytest.raises(ValueError):
        prune_orphan_locks(tmp_path, suffix="")


def test_remove_reenters_a_lock_this_thread_already_holds(tmp_path: Path) -> None:
    path = tmp_path / "a.json"
    mapping = FileMap(path)
    mapping.create({"n": 1})
    lock = mapping._lock
    lock.acquire()
    try:
        with _Alarm(2):
            mapping.remove()
        assert not path.exists()
        assert not lock_path_for(path).exists()
        assert mapping.document is None
    finally:
        if lock._depth:
            lock.release()


def test_legacy_delete_and_move_drop_the_sidecar(tmp_path: Path) -> None:
    kind = order_book_for_directory(tmp_path / "records")
    record = kind(data={"_id": "rec-1", "label": "alpha"})
    record.dump()
    directory = tmp_path / "records"
    assert (directory / ".rec-1.json.lock").is_file()
    kind.delete_order_id("rec-1")
    assert not (directory / "rec-1.json").exists()
    assert not (directory / ".rec-1.json.lock").exists()

    other = kind(data={"_id": "rec-2", "label": "beta"})
    other.dump()
    other.move_completed()
    assert not (directory / "rec-2.json").exists()
    assert not (directory / ".rec-2.json.lock").exists()
    moved = json.loads((directory / "completed" / "rec-2.json").read_text())
    assert moved["label"] == "beta"
    assert moved["_done"] is True


def test_delete_document_function_matches_dirmap(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    FileMap(path).create({"n": 1})
    delete_document(path)
    assert not path.exists()
    assert not lock_path_for(path).exists()
