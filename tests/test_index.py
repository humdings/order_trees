"""A directory index is derived. Readers fall back when it is not fresh."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from order_trees import (
    DirMap,
    FileMap,
    delete_document,
    prune_orphan_locks,
    read_documents,
    rebuild_index,
    verify_index,
)
from order_trees.locking import transfer_document
from order_trees.errors import EmptyFileError
from order_trees.index import index_paths, main
from order_trees.locking import lock_path_for
from tests.helpers import CountingCodec
from tests.mp_workers import index_mutator, index_pruner


def _spawn():
    import multiprocessing

    return multiprocessing.get_context("spawn")


def test_rebuild_is_deterministic_and_round_trips(tmp_path: Path) -> None:
    records = DirMap(tmp_path)
    records["a"] = {"label": "alpha", "count": 3}
    records["b"] = {"label": "beta", "nested": {"k": 1}}
    (tmp_path / ".hidden.json").write_text('{"no": 1}', encoding="utf-8")
    first = records.rebuild_index()
    index, stamp, lock = index_paths(tmp_path)
    assert first.fresh
    assert first.documents == 2
    assert lock.is_file()
    index_bytes = index.read_bytes()
    stamp_bytes = stamp.read_bytes()
    second = rebuild_index(tmp_path)
    assert second.generation == first.generation
    assert index.read_bytes() == index_bytes
    assert stamp.read_bytes() == stamp_bytes
    assert read_documents(tmp_path) == {
        "a": {"label": "alpha", "count": 3},
        "b": {"label": "beta", "nested": {"k": 1}},
    }
    records["a"]["count"] = 4
    assert records.documents()["a"]["count"] == 4
    incremental = index.read_bytes()
    rebuild_index(tmp_path)
    assert index.read_bytes() == incremental

    empty = tmp_path / "empty"
    empty.mkdir()
    status = rebuild_index(empty)
    assert status.documents == 0
    assert read_documents(empty) == {}
    empty_bytes = index_paths(empty)[0].read_bytes()
    rebuild_index(empty)
    assert index_paths(empty)[0].read_bytes() == empty_bytes

    file_path = tmp_path / "not-a-dir"
    file_path.write_text("x", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        rebuild_index(file_path)


def test_documents_use_the_index_and_fall_back_when_it_is_gone(tmp_path: Path) -> None:
    codec = CountingCodec()
    records = DirMap(tmp_path, codec)
    records["a"] = {"n": 1}
    records["b"] = {"n": 2}
    records.rebuild_index()
    codec.loads = 0
    assert records.documents() == {"a": {"n": 1}, "b": {"n": 2}}
    assert records.documents() == {"a": {"n": 1}, "b": {"n": 2}}
    assert codec.loads == 0

    index, stamp, _lock = index_paths(tmp_path)
    index.unlink()
    stamp.unlink()
    codec.loads = 0
    assert records.documents() == {"a": {"n": 1}, "b": {"n": 2}}
    assert codec.loads >= 2

    records.rebuild_index()
    (tmp_path / "a.json").write_text('{"n": 9}', encoding="utf-8")
    codec.loads = 0
    assert records.documents()["a"]["n"] == 9
    assert codec.loads >= 1
    status = records.verify_index()
    assert not status.fresh
    assert status.reason == "signature"
    assert "a" in records
    assert list(records) == ["a", "b"]

    records.rebuild_index()
    assert records.verify_index().fresh
    stamp.write_text("0\n", encoding="ascii")
    codec.loads = 0
    assert read_documents(tmp_path, codec=codec) == {"a": {"n": 9}, "b": {"n": 2}}
    assert codec.loads >= 2
    assert verify_index(tmp_path).reason == "stamp"

    index.write_text("{", encoding="utf-8")
    assert read_documents(tmp_path)["b"]["n"] == 2
    assert verify_index(tmp_path).reason == "corrupt"

    records.rebuild_index()
    (tmp_path / "a.json").unlink()
    assert "a" not in records
    assert records.documents() == {"b": {"n": 2}}
    assert not records.verify_index().fresh


def test_writers_keep_the_index_fresh(tmp_path: Path) -> None:
    records = DirMap(tmp_path)
    records["a"] = {"label": "alpha", "count": 1, "child": {"k": 0}}
    records["b"] = {"n": 1}
    records.rebuild_index()

    records["a"]["count"] = 2
    records["a"]["child"]["k"] = 5
    records["a"].update({"flag": True})
    records["b"].pop("n")
    assert records.verify_index().fresh
    assert records.documents()["a"]["count"] == 2
    assert records.documents()["a"]["child"] == {"k": 5}
    assert records.documents()["a"]["flag"] is True
    assert records.documents()["b"] == {}

    held = records["b"]
    popped = records.pop("b")
    assert popped == {} or isinstance(popped, dict)
    assert not (tmp_path / "b.json").exists()
    assert not lock_path_for(tmp_path / "b.json").exists()
    assert records.verify_index().fresh
    assert "b" not in records.documents()
    assert held.document is None

    records["c"] = {"n": 4}
    mapping = records["c"]
    mapping["n"] = 5
    mapping.remove()
    assert not (tmp_path / "c.json").exists()
    assert records.verify_index().fresh

    records["d"] = {"n": 1}
    delete_document(tmp_path / "d.json")
    assert records.verify_index().fresh
    assert "d" not in read_documents(tmp_path)

    with records.batch():
        records["a"]["count"] = 8
        if "e" not in records:
            records["e"] = {"n": 1}
        del records["e"]
        assert records.documents()["a"]["count"] == 8
        assert "e" not in records.documents()
    assert records.verify_index().fresh
    assert records.documents()["a"]["count"] == 8

    with pytest.raises(RuntimeError):
        with records.batch():
            del records["a"]
            raise RuntimeError("stop")
    assert "a" in records
    assert records.verify_index().fresh

    index, _stamp, _lock = index_paths(tmp_path)
    index.unlink()
    records["a"]["count"] = 11
    assert not index.exists()
    _stamp = index_paths(tmp_path)[1]
    if _stamp.exists():
        _stamp.unlink()
    records.rebuild_index()
    index_paths(tmp_path)[1].unlink()
    records["a"]["count"] = 12
    assert records.verify_index().fresh
    assert records.documents()["a"]["count"] == 12


def test_crash_before_publish_is_stale_and_not_wrong(tmp_path: Path, monkeypatch) -> None:
    records = DirMap(tmp_path)
    records["a"] = {"n": 1}
    records["b"] = {"n": 2}
    records.rebuild_index()

    def boom(*_args, **_kwargs):
        raise RuntimeError("crash")

    monkeypatch.setattr("order_trees.index._publish", boom)
    records["a"] = {"n": 7}
    assert json.loads((tmp_path / "a.json").read_text())["n"] == 7
    status = verify_index(tmp_path)
    assert not status.fresh
    assert status.reason == "stamp"
    assert read_documents(tmp_path) == {"a": {"n": 7}, "b": {"n": 2}}


def test_failed_write_restores_a_fresh_index(tmp_path: Path, monkeypatch) -> None:
    records = DirMap(tmp_path)
    records["a"] = {"n": 1}
    records.rebuild_index()
    from order_trees import atomic as atomic_mod
    from order_trees import filemap as filemap_mod

    def boom(path, payload):
        if Path(path).name == "a.json":
            raise OSError("full")
        return atomic_mod.atomic_write(path, payload)

    monkeypatch.setattr(filemap_mod, "atomic_write", boom)
    with pytest.raises(OSError):
        records["a"] = {"n": 9}
    assert json.loads((tmp_path / "a.json").read_text())["n"] == 1
    assert verify_index(tmp_path).fresh


def test_reads_do_not_write(tmp_path: Path, monkeypatch) -> None:
    records = DirMap(tmp_path)
    records["a"] = {"n": 1, "label": "alpha"}
    records.rebuild_index()
    expected = {"a": {"n": 1, "label": "alpha"}}

    def boom(*_args, **_kwargs):
        raise AssertionError("read path wrote a file")

    monkeypatch.setattr("order_trees.index.atomic_write", boom)
    monkeypatch.setattr("order_trees.atomic.atomic_write", boom)
    assert read_documents(tmp_path) == expected
    assert verify_index(tmp_path).fresh

    index_paths(tmp_path)[1].write_bytes(b"0\n")
    assert read_documents(tmp_path) == expected
    assert not verify_index(tmp_path).fresh

    os.chmod(tmp_path, 0o555)
    try:
        assert read_documents(tmp_path) == expected
        status = verify_index(tmp_path)
        assert not status.fresh
    finally:
        os.chmod(tmp_path, 0o755)


def test_transfer_updates_both_directories(tmp_path: Path) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    plain = tmp_path / "plain"
    source.mkdir()
    dest.mkdir()
    plain.mkdir()
    records = DirMap(source)
    records["a"] = {"n": 1}
    records["b"] = {"n": 2}
    records.rebuild_index()
    DirMap(dest).rebuild_index()

    transfer_document(source / "a.json", dest / "a.json")
    assert not (source / "a.json").exists()
    assert not lock_path_for(source / "a.json").exists()
    assert verify_index(source).fresh
    assert read_documents(source) == {"b": {"n": 2}}
    assert verify_index(dest).fresh
    assert read_documents(dest) == {"a": {"n": 1}}

    transfer_document(source / "b.json", source / "c.json")
    assert verify_index(source).fresh
    assert read_documents(source) == {"c": {"n": 2}}

    transfer_document(source / "c.json", plain / "c.json")
    assert not index_paths(plain)[0].exists()
    assert read_documents(source) == {}
    assert verify_index(source).fresh
    assert json.loads((plain / "c.json").read_text())["n"] == 2


def test_prune_leaves_the_index_and_a_stale_index_is_not_trusted(tmp_path: Path) -> None:
    records = DirMap(tmp_path)
    records["a"] = {"n": 1}
    records["b"] = {"n": 2}
    records.rebuild_index()
    index, stamp, index_lock = index_paths(tmp_path)
    sidecar = lock_path_for(tmp_path / "b.json")
    (tmp_path / "b.json").unlink()
    removed = prune_orphan_locks(tmp_path)
    assert sidecar in removed
    assert not sidecar.exists()
    assert index.is_file() and stamp.is_file() and index_lock.is_file()
    assert not verify_index(tmp_path).fresh
    assert read_documents(tmp_path) == {"a": {"n": 1}}

    records.rebuild_index()
    assert verify_index(tmp_path).fresh
    assert prune_orphan_locks(tmp_path) == []
    assert index.is_file() and stamp.is_file() and index_lock.is_file()

    (tmp_path / "z.json").write_bytes(b"")
    with pytest.raises(EmptyFileError):
        read_documents(tmp_path)
    (tmp_path / "z.json").unlink()

    other = tmp_path / "custom"
    other.mkdir()
    folder = DirMap(other, suffix=".data")
    folder["a"] = {"n": 1}
    folder.rebuild_index()
    assert folder.verify_index().fresh
    assert read_documents(other, suffix=".data") == {"a": {"n": 1}}
    assert verify_index(other, suffix=".json").reason == "suffix"


def test_concurrent_writers_leave_a_fresh_index(tmp_path: Path) -> None:
    records = DirMap(tmp_path)
    keys = ["a", "b", "c", "d"]
    for key in keys:
        records[key] = {"n": 0, "pad": "p"}
    records.rebuild_index()
    records.close()

    ctx = _spawn()
    procs = [
        ctx.Process(target=index_mutator, args=(str(tmp_path), keys, 25, seed))
        for seed in range(4)
    ]
    procs.append(ctx.Process(target=index_pruner, args=(str(tmp_path), 40)))
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(30)
        assert proc.exitcode == 0

    manual: dict[str, dict] = {}
    for path in tmp_path.iterdir():
        name = path.name
        if not path.is_file() or name.startswith(".") or not name.endswith(".json"):
            continue
        manual[name[: -len(".json")]] = json.loads(path.read_text(encoding="utf-8"))
    assert read_documents(tmp_path) == manual
    status = verify_index(tmp_path)
    assert status.fresh, status.reason
    assert status.documents == len(manual)


def test_verify_catches_a_self_consistent_lie(tmp_path: Path) -> None:
    records = DirMap(tmp_path)
    records["a"] = {"n": 1}
    records.rebuild_index()
    from order_trees.index import _publish, _read_index

    loaded = _read_index(tmp_path)
    assert loaded is not None
    loaded.entries["a"]["document"] = {"n": 99}
    _publish(tmp_path, loaded.suffix, loaded.entries)
    status = verify_index(tmp_path)
    assert not status.fresh
    assert status.reason == "content"


def test_cli_rebuild_and_verify(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    records = DirMap(tmp_path)
    records["a"] = {"n": 1}
    assert main(["rebuild", str(tmp_path)]) == 0
    assert main(["verify", str(tmp_path)]) == 0
    index_paths(tmp_path)[1].write_text("0\n", encoding="ascii")
    assert main(["verify", str(tmp_path)]) == 1
    missing = tmp_path / "missing"
    assert main(["rebuild", str(missing)]) == 2
    assert "stale" in capsys.readouterr().out


def test_directory_load_benchmark_harness(tmp_path: Path) -> None:
    from order_trees.benchmark import bench_directory_loads

    rows = bench_directory_loads(counts=(3,), rounds=1)
    assert [row["kind"] for row in rows] == ["scan", "index"]
    assert all(row["loaded"] == 3 for row in rows)
    assert all(row["cold_ms"] >= 0 and row["warm_ms"] >= 0 for row in rows)


def test_standalone_filemap_updates_an_index(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    mapping = FileMap(path)
    mapping.create({"n": 1})
    rebuild_index(tmp_path)
    mapping["n"] = 2
    mapping.update(label="beta")
    assert verify_index(tmp_path).fresh
    assert read_documents(tmp_path) == {"state": {"n": 2, "label": "beta"}}
    removed = mapping.pop("label")
    assert removed == "beta"
    assert verify_index(tmp_path).fresh
    assert read_documents(tmp_path)["state"] == {"n": 2}
