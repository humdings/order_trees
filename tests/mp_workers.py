"""Process entry points. Kept importable so spawn can find them."""

from __future__ import annotations


def set_key(path: str, key: str, value: object) -> None:
    from order_trees import FileMap

    FileMap(path)[key] = value


def bump(path: str, times: int) -> None:
    from order_trees import FileMap

    mapping = FileMap(path)
    for _ in range(times):
        mapping.modify("n", lambda value: value + 1, default=0)
    mapping.close()


def spin_write(path: str) -> None:
    from order_trees import FileMap

    mapping = FileMap(path)
    index = 0
    while True:
        mapping["v"] = "y" * (64 + (index % 17))
        mapping["i"] = index
        index += 1


def replace_file(path: str, payload: bytes) -> None:
    import os
    from pathlib import Path

    target = Path(path)
    tmp = target.with_name(f".editor-{os.getpid()}.tmp")
    tmp.write_bytes(payload)
    os.replace(tmp, target)


def hold_lock(lock_path: str, ready: str, release: str) -> None:
    import time
    from pathlib import Path

    from order_trees.locking import FcntlLock

    lock = FcntlLock(lock_path)
    with lock:
        Path(ready).write_text("held")
        while not Path(release).exists():
            time.sleep(0.01)


def dirmap_delete(directory: str, key: str, started: str, done: str) -> None:
    from pathlib import Path

    from order_trees import DirMap

    Path(started).write_text("1")
    book = DirMap(directory)
    try:
        del book[key]
    except KeyError:
        Path(done).write_text("missing")
        return
    Path(done).write_text("deleted")


def block_on_lock_then_mark(lock_path: str, mark: str) -> None:
    from pathlib import Path

    from order_trees.locking import FcntlLock

    lock = FcntlLock(lock_path)
    lock.acquire()
    try:
        text = "held" if lock.holds_entry() else "mismatch"
        Path(mark).write_text(text)
    finally:
        lock.release()


def stress_writer(directory: str, key: str, cycles: int) -> None:
    from order_trees import DirMap
    from order_trees.errors import Gone

    book = DirMap(directory)
    for index in range(cycles):
        payload = {"n": index, "who": "writer"}
        wrote = False
        for _ in range(100):
            try:
                book[key] = payload
                wrote = True
                break
            except Gone:
                continue
        if not wrote:
            raise RuntimeError(f"could not write {payload!r}")
    book.close()


def index_mutator(directory: str, keys: list[str], cycles: int, seed: int) -> None:
    from order_trees import DirMap
    from order_trees.errors import Conflict, Gone

    book = DirMap(directory)
    for i in range(cycles):
        key = keys[(i + seed) % len(keys)]
        op = (i + seed) % 6
        try:
            if op == 0:
                book[key] = {"n": i, "seed": seed, "pad": "p" * (4 + (i % 7))}
            elif op == 1:
                if key in book:
                    book[key]["n"] = i
            elif op == 2:
                if key in book:
                    book[key].update({"n": i, "flag": True})
            elif op == 3:
                book.pop(key)
            elif op == 4:
                with book.batch():
                    if key in book:
                        del book[key]
                    other = keys[(i + 1) % len(keys)]
                    book[other] = {"n": i, "batch": seed}
            elif key in book:
                book[key].pop("pad", None)
        except (KeyError, Gone, Conflict, FileNotFoundError, OSError):
            continue
    book.close()


def index_pruner(directory: str, cycles: int) -> None:
    import time

    from order_trees import prune_orphan_locks

    for _ in range(cycles):
        prune_orphan_locks(directory)
        time.sleep(0.001)


def stress_deleter(directory: str, key: str, cycles: int) -> None:
    from order_trees import DirMap

    book = DirMap(directory)
    for _ in range(cycles):
        try:
            del book[key]
        except KeyError:
            pass
    book.close()
