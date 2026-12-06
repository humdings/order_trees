"""Lookup latency, and the cost of loading every document in a directory.

Run ``python -m order_trees.benchmark``. The unchanged path is a memory
hit after a cheap staleness check. The changed path includes that check
plus a parse. The rewrite itself is not included in the changed-path time.

The directory table is a full load of many small documents. ``scan`` reads
every file. ``index`` uses a rebuilt directory index. Cold is the first
load in a fresh process after a best-effort cache drop. Warm is the next
load on the same mapping.
"""

from __future__ import annotations

import os
import statistics
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from order_trees.codec import JsonCodec
from order_trees.filemap import FileMap


def _median_ns(samples: list[int]) -> float:
    return float(statistics.median(samples)) if samples else 0.0


def bench_unchanged(
    path: Path,
    reload: Any,
    rounds: int = 4000,
    codec: Any = None,
) -> dict[str, Any]:
    m = FileMap(path, codec, reload=reload)
    if path.is_file():
        m["k"] = 1
        m["pad"] = "x" * 32
    else:
        m.create({"k": 1, "pad": "x" * 32})
    for _ in range(50):
        m["k"]
    start = time.perf_counter_ns()
    for _ in range(rounds):
        m["k"]
    elapsed = time.perf_counter_ns() - start
    m.close()
    return {
        "reload": reload if isinstance(reload, str) or reload is None else type(reload).__name__,
        "path": "unchanged",
        "rounds": rounds,
        "ns_per_lookup": elapsed / rounds,
    }


def bench_changed(
    path: Path,
    reload: Any,
    rounds: int = 400,
    codec: Any = None,
) -> dict[str, Any]:
    codec = codec if codec is not None else JsonCodec()
    m = FileMap(path, codec, reload=reload)
    if path.is_file():
        m["k"] = 0
        m["pad"] = "x" * 32
    else:
        m.create({"k": 0, "pad": "x" * 32})
    blobs = [codec.dump({"k": i, "pad": "x" * 32}) for i in range(2)]
    # Warm the watcher so the first measured lookup is not the initial load.
    tmp = path.with_name(".bench-warm.tmp")
    tmp.write_bytes(blobs[1])
    os.replace(tmp, path)
    deadline = time.perf_counter() + 2.0
    while m["k"] != 1 and time.perf_counter() < deadline:
        time.sleep(0.01)
    samples: list[int] = []
    for i in range(rounds):
        blob = blobs[i % 2]
        tmp = path.with_name(f".bench-{i}.tmp")
        tmp.write_bytes(blob)
        os.replace(tmp, path)
        start = time.perf_counter_ns()
        value = m["k"]
        samples.append(time.perf_counter_ns() - start)
        if value != i % 2:
            # watchfiles can lag a step; wait once so the sample still counts
            # a lookup that observed the new bytes.
            found = value
            wait_until = time.perf_counter() + 1.0
            while found != i % 2 and time.perf_counter() < wait_until:
                time.sleep(0.01)
                start = time.perf_counter_ns()
                found = m["k"]
                samples[-1] = time.perf_counter_ns() - start
            if found != i % 2:
                raise AssertionError(f"lookup missed change: got {found}, want {i % 2}")
    m.close()
    return {
        "reload": reload if isinstance(reload, str) or reload is None else type(reload).__name__,
        "path": "changed",
        "rounds": rounds,
        "ns_per_lookup": _median_ns(samples),
    }


def run(
    strategies: Optional[list[Any]] = None,
    unchanged_rounds: int = 4000,
    changed_rounds: int = 300,
) -> list[dict[str, Any]]:
    if strategies is None:
        strategies = ["stat", "inotify"]
    rows = []
    for spec in strategies:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bench.json"
            try:
                rows.append(bench_unchanged(path, spec, unchanged_rounds))
                rows.append(bench_changed(path, spec, changed_rounds))
            except OSError as exc:
                rows.append(
                    {
                        "reload": spec,
                        "path": "unavailable",
                        "rounds": 0,
                        "ns_per_lookup": None,
                        "error": str(exc),
                    }
                )
    return rows


def format_rows(rows: list[dict[str, Any]]) -> str:
    lines = [f"{'reload':<12} {'path':<12} {'ns/lookup':>12} {'rounds':>8}"]
    for row in rows:
        ns = row.get("ns_per_lookup")
        shown = f"{ns:,.0f}" if isinstance(ns, (int, float)) else str(row.get("error", ""))
        lines.append(
            f"{str(row['reload']):<12} {str(row['path']):<12} {shown:>12} {row['rounds']:>8}"
        )
    return "\n".join(lines)


def _write_sample(directory: Path, count: int) -> None:
    for i in range(count):
        payload = {
            "label": f"item-{i:05d}",
            "count": i,
            "flag": i % 2 == 0,
            "pad": "x" * 24,
        }
        (directory / f"{i:05d}.json").write_bytes(
            json_dumps(payload)
        )


def json_dumps(payload: dict[str, Any]) -> bytes:
    import json

    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def _drop_cache(directory: Path) -> bool:
    """Ask the kernel to drop cached pages. Best effort, and not a guarantee."""
    if not hasattr(os, "posix_fadvise"):
        return False
    advice = os.POSIX_FADV_DONTNEED
    paths = [path for path in directory.iterdir() if path.is_file()]
    for path in paths:
        try:
            fd = os.open(path, os.O_RDONLY)
        except OSError:
            continue
        try:
            os.posix_fadvise(fd, 0, 0, advice)
        except OSError:
            pass
        finally:
            os.close(fd)
    return True


_MEASURE = """
import sys
import time
from order_trees import DirMap
directory = sys.argv[1]
book = DirMap(directory)
started = time.perf_counter()
docs = book.documents()
cold = time.perf_counter() - started
started = time.perf_counter()
again = book.documents()
warm = time.perf_counter() - started
if again != docs:
    raise SystemExit("warm load disagreed with cold load")
print(f"{cold:.9f} {warm:.9f} {len(docs)}")
book.close()
"""


def _measure_once(directory: Path) -> tuple[float, float, int]:
    import subprocess
    import sys

    env = os.environ.copy()
    root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    completed = subprocess.run(
        [sys.executable, "-c", _MEASURE, str(directory)],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    cold_s, warm_s, count = completed.stdout.split()
    return float(cold_s), float(warm_s), int(count)


def bench_directory_loads(
    counts: tuple[int, ...] = (800, 5000),
    rounds: int = 3,
) -> list[dict[str, Any]]:
    """Cold and warm full loads, scanning files and then using an index.

    Cold drops the page cache with ``posix_fadvise`` when the platform has
    it, then loads in a new process. Warm is the second load in that process.
    """
    from order_trees.index import rebuild_index

    rows: list[dict[str, Any]] = []
    for count in counts:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            _write_sample(directory, count)
            scan_cold: list[float] = []
            scan_warm: list[float] = []
            seen = 0
            dropped = False
            for _ in range(rounds):
                dropped = _drop_cache(directory) or dropped
                cold_s, warm_s, seen = _measure_once(directory)
                scan_cold.append(cold_s)
                scan_warm.append(warm_s)
            rebuild_index(directory)
            index_cold: list[float] = []
            index_warm: list[float] = []
            for _ in range(rounds):
                dropped = _drop_cache(directory) or dropped
                cold_s, warm_s, seen = _measure_once(directory)
                index_cold.append(cold_s)
                index_warm.append(warm_s)
            rows.append(
                {
                    "documents": count,
                    "kind": "scan",
                    "cold_ms": statistics.median(scan_cold) * 1000.0,
                    "warm_ms": statistics.median(scan_warm) * 1000.0,
                    "rounds": rounds,
                    "loaded": seen,
                    "cache_drop": dropped,
                }
            )
            rows.append(
                {
                    "documents": count,
                    "kind": "index",
                    "cold_ms": statistics.median(index_cold) * 1000.0,
                    "warm_ms": statistics.median(index_warm) * 1000.0,
                    "rounds": rounds,
                    "loaded": seen,
                    "cache_drop": dropped,
                }
            )
    return rows


def format_directory_rows(rows: list[dict[str, Any]]) -> str:
    lines = [
        f"{'docs':>8} {'kind':<8} {'cold_ms':>10} {'warm_ms':>10} {'rounds':>8}"
    ]
    for row in rows:
        lines.append(
            f"{row['documents']:>8} {row['kind']:<8} {row['cold_ms']:>10.3f} "
            f"{row['warm_ms']:>10.3f} {row['rounds']:>8}"
        )
    if rows:
        drop = "posix_fadvise" if rows[0].get("cache_drop") else "not-available"
        lines.append(f"cache_drop={drop}")
    return "\n".join(lines)


def main() -> None:
    rows = run()
    print(format_rows(rows))
    print()
    directory_rows = bench_directory_loads()
    print(format_directory_rows(directory_rows))


if __name__ == "__main__":
    main()
