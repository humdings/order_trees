"""Derived index of the documents in one directory.

The JSON files are the source of truth. The index is a cache of their
parsed objects plus the signature of each file. Delete the index and the
next read scans the directory. ``rebuild_index`` writes the same bytes
again for the same files.

Readers use the index only when it is fresh. Fresh means the stamp file
matches the generation inside the index, that generation is the hash of
the entries, and every document's name, ``mtime_ns``, ``ctime_ns``, size,
and inode match the directory. Anything else, including a missing index,
is a scan. Checking freshness only reads. It does not create files and it
does not repair a stale index.

Writers update the index when one is already present. The document lock is
held first, then the index lock. The stamp is cleared before the document
changes and rewritten only after the new index bytes are durable. A crash
in between leaves a stamp that does not match, so a reader scans instead
of trusting the old entries.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, Union

from order_trees.atomic import atomic_write, durable_unlink
from order_trees.codec import Codec, JsonCodec
from order_trees.errors import DocumentError, EmptyFileError
from order_trees.locking import FcntlLock, _normalize_suffix
from order_trees.reload import file_signature, is_directory

INDEX_VERSION = 1
INDEX_FILENAME = ".order_trees.index"
STAMP_FILENAME = ".order_trees.index.gen"
LOCK_FILENAME = ".order_trees.index.lock"
_STALE_STAMP = b"0\n"

PathLike = Union[str, os.PathLike[str]]
Signature = tuple[int, int, int, int]


@dataclass(frozen=True)
class IndexStatus:
    """Result of ``rebuild_index`` or ``verify_index``.

    ``reason`` is ``fresh`` when the index matches the directory. Otherwise
    it is ``missing``, ``stamp``, ``names``, ``signature``, ``corrupt``,
    ``suffix``, ``version``, or ``content``. ``content`` means the
    signatures matched and a byte-for-byte re-read did not.
    """

    fresh: bool
    reason: str
    documents: int = 0
    generation: Optional[str] = None


class DocumentCache:
    """In-process copy of the last full load for one directory.

    The next load still stats every document. It parses again only when a
    signature, the index file, or the stamp changed.
    """

    def __init__(self) -> None:
        self.mode: Optional[str] = None
        self.suffix: Optional[str] = None
        self.index_sig: Any = None
        self.stamp: Optional[str] = None
        self.sigs: dict[str, Signature] = {}
        self.docs: dict[str, dict[str, Any]] = {}


def index_paths(directory: PathLike) -> tuple[Path, Path, Path]:
    """``(index, stamp, lock)`` paths inside *directory*."""
    directory = Path(directory)
    return (
        directory / INDEX_FILENAME,
        directory / STAMP_FILENAME,
        directory / LOCK_FILENAME,
    )


def read_documents(
    directory: PathLike,
    *,
    suffix: str = ".json",
    codec: Optional[Codec] = None,
    cache: Optional[DocumentCache] = None,
) -> dict[str, dict[str, Any]]:
    """Plain documents in *directory*, from the index when it is fresh.

    A missing directory is an empty mapping. A path that is not a directory
    raises ``NotADirectoryError``. A missing, stale, or unreadable index
    falls back to reading each document. This function does not write.
    """
    directory = Path(directory)
    suffix = _normalize_suffix(suffix)
    codec = codec if codec is not None else JsonCodec()
    if cache is None:
        cache = DocumentCache()
    if not directory.exists():
        return {}
    if not is_directory(directory):
        raise NotADirectoryError(directory)

    index_file, stamp_file, _lock_file = index_paths(directory)
    index_sig = file_signature(index_file)
    stamp = _stamp_text(stamp_file)
    if (
        cache.mode == "index"
        and cache.suffix == suffix
        and cache.index_sig == index_sig
        and index_sig is not None
        and cache.stamp == stamp
    ):
        disk = _scan_signatures(directory, suffix)
        if disk == cache.sigs:
            return _copy_docs(cache.docs)

    loaded = _fresh_index(directory, suffix)
    if loaded is not None:
        confirmed = file_signature(index_file)
        if confirmed == loaded["index_sig"] and _stamp_text(stamp_file) == loaded["stamp"]:
            cache.mode = "index"
            cache.suffix = suffix
            cache.index_sig = confirmed
            cache.stamp = loaded["stamp"]
            cache.sigs = dict(loaded["sigs"])
            cache.docs = _copy_docs(loaded["docs"])
            return _copy_docs(cache.docs)

    disk = _scan_signatures(directory, suffix)
    if cache.mode == "scan" and cache.suffix == suffix and cache.sigs == disk:
        return _copy_docs(cache.docs)

    docs: dict[str, dict[str, Any]] = {}
    sigs: dict[str, Signature] = {}
    for key in sorted(disk):
        path = directory / f"{key}{suffix}"
        try:
            docs[key] = _load_object(path, codec)
        except FileNotFoundError:
            continue
        current = file_signature(path)
        if current is None:
            docs.pop(key, None)
            continue
        sigs[key] = current
    cache.mode = "scan"
    cache.suffix = suffix
    cache.index_sig = None
    cache.stamp = None
    cache.sigs = sigs
    cache.docs = _copy_docs(docs)
    return _copy_docs(cache.docs)


def rebuild_index(
    directory: PathLike,
    *,
    suffix: str = ".json",
    codec: Optional[Codec] = None,
) -> IndexStatus:
    """Replace the index with one built from the documents now on disk.

    The directory must already exist. Two rebuilds of unchanged files write
    the same index bytes and the same stamp. Holds the index lock across
    the scan and the publish so a writer cannot land an update in between.
    """
    directory = _existing_directory(directory)
    suffix = _normalize_suffix(suffix)
    codec = codec if codec is not None else JsonCodec()
    _lock_file = index_paths(directory)[2]
    lock = FcntlLock(_lock_file)
    lock.acquire()
    try:
        entries = _entries_from_disk(directory, suffix, codec)
        generation = _publish(directory, suffix, entries)
    finally:
        lock.release()
    return IndexStatus(True, "fresh", len(entries), generation)


def verify_index(
    directory: PathLike,
    *,
    suffix: str = ".json",
    codec: Optional[Codec] = None,
) -> IndexStatus:
    """Report whether the index matches the documents. Does not write.

    A fresh structural check is followed by parsing every document and
    comparing it to the indexed object. ``content`` means the signatures
    agreed and the objects did not.
    """
    directory = Path(directory)
    suffix = _normalize_suffix(suffix)
    codec = codec if codec is not None else JsonCodec()
    if not directory.exists():
        return IndexStatus(False, "missing")
    if not is_directory(directory):
        raise NotADirectoryError(directory)
    loaded = _fresh_index(directory, suffix)
    if loaded is None:
        return IndexStatus(False, _fresh_failure(directory, suffix))
    for key, document in loaded["docs"].items():
        path = directory / f"{key}{suffix}"
        try:
            on_disk = _load_object(path, codec)
        except (OSError, DocumentError):
            return IndexStatus(False, "content", len(loaded["docs"]), loaded["generation"])
        if on_disk != document:
            return IndexStatus(False, "content", len(loaded["docs"]), loaded["generation"])
    return IndexStatus(True, "fresh", len(loaded["docs"]), loaded["generation"])


class IndexTransaction:
    """Index locks held across one document mutation.

    ``activate`` clears the stamp of each live index whose suffix matches
    the documents being changed. ``finish`` publishes new entries and then
    drops the locks. ``abort`` puts the previous stamps back when the
    document mutation did not happen. Closing twice is safe.

    The index file is the switch. A directory with no index is not given
    one. A lock file left behind after the index was deleted does not turn
    maintenance back on.
    """

    def __init__(self, documents: Sequence[PathLike]) -> None:
        self._documents = [Path(path) for path in documents]
        self._held: list[tuple[Path, FcntlLock]] = []
        self._state: dict[Path, _LoadedIndex] = {}
        self._closed = False

    @property
    def acquired(self) -> bool:
        return bool(self._held)

    def holds(self, directory: PathLike) -> bool:
        key = _dir_key(Path(directory))
        return any(held == key for held, _lock in self._held)

    def is_live(self, directory: PathLike) -> bool:
        return _dir_key(Path(directory)) in self._state

    def activate(self) -> dict[Path, Optional[bytes]]:
        """Clear stamps for live indexes. Return the stamps to restore."""
        previous: dict[Path, Optional[bytes]] = {}
        directories = sorted(
            {_dir_key(path.parent) for path in self._documents},
            key=lambda item: os.fspath(item),
        )
        for directory in directories:
            if not _index_activity(directory):
                continue
            lock = FcntlLock(index_paths(directory)[2])
            lock.acquire()
            self._held.append((directory, lock))
            index_file = index_paths(directory)[0]
            if not index_file.is_file():
                continue
            loaded = _read_index(directory)
            if loaded is None:
                previous[directory] = _read_stamp_bytes(directory)
                _write_stamp_bytes(directory, _STALE_STAMP)
                continue
            if not _any_relevant(self._documents, loaded.suffix):
                lock.release()
                self._held.pop()
                continue
            previous[directory] = _read_stamp_bytes(directory)
            _write_stamp_bytes(directory, _STALE_STAMP)
            self._state[directory] = loaded
        return previous

    def restore(self, previous: Mapping[Path, Optional[bytes]]) -> None:
        """Put back stamps cleared by ``activate`` when nothing was published.

        A corrupt index is not in ``_state``. Its stamp stays cleared so a
        reader does not trust it.
        """
        for directory, blob in previous.items():
            if directory not in self._state:
                continue
            if blob is None:
                _remove_stamp(directory)
            else:
                _write_stamp_bytes(directory, blob)

    def finish(
        self,
        *,
        upserts: Sequence[tuple[Path, Mapping[str, Any], Signature]] = (),
        removals: Sequence[Path] = (),
        abandon: Sequence[Path] = (),
    ) -> None:
        """Publish entry changes, release locks, then catch a new index.

        Publish errors are swallowed. The document change has already
        landed, and a half-updated stamp stays stale so readers scan.
        Directories this transaction did not lock are retried once after
        the locks are released, in path order, so a rebuild that created
        an index during the mutation is patched without a lock inversion.
        """
        try:
            self._publish(upserts=upserts, removals=removals, abandon=abandon)
        except Exception:
            return
        missed = self._unheld(upserts, removals)
        self.close()
        if not missed:
            return
        if not any(_index_activity(path.parent) for path in missed):
            return
        extra = IndexTransaction(missed)
        try:
            extra.activate()
            try:
                extra._publish(upserts=upserts, removals=removals, abandon=abandon)
            except Exception:
                return
        finally:
            extra.close()

    def abort(self, previous: Mapping[Path, Optional[bytes]]) -> None:
        try:
            self.restore(previous)
        except Exception:
            return
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for _directory, lock in reversed(self._held):
            try:
                lock.release()
            except Exception:
                continue
        self._held.clear()

    def _unheld(
        self,
        upserts: Sequence[tuple[Path, Mapping[str, Any], Signature]],
        removals: Sequence[Path],
    ) -> list[Path]:
        held = {directory for directory, _lock in self._held}
        missed: list[Path] = []
        seen: set[Path] = set()
        for path, _document, _signature in upserts:
            directory = _dir_key(path.parent)
            if directory in held or directory in seen:
                continue
            seen.add(directory)
            missed.append(path)
        for path in removals:
            directory = _dir_key(path.parent)
            if directory in held or directory in seen:
                continue
            seen.add(directory)
            missed.append(path)
        return missed

    def _publish(
        self,
        *,
        upserts: Sequence[tuple[Path, Mapping[str, Any], Signature]],
        removals: Sequence[Path],
        abandon: Sequence[Path],
    ) -> None:
        abandoned = {_dir_key(Path(path)) for path in abandon}
        grouped_upserts: dict[Path, list[tuple[Path, Mapping[str, Any], Signature]]] = {}
        grouped_removals: dict[Path, list[Path]] = {}
        for path, document, signature in upserts:
            grouped_upserts.setdefault(_dir_key(path.parent), []).append(
                (Path(path), document, signature)
            )
        for path in removals:
            grouped_removals.setdefault(_dir_key(Path(path).parent), []).append(Path(path))
        for directory, loaded in self._state.items():
            if directory in abandoned:
                continue
            entries = dict(loaded.entries)
            for path in grouped_removals.get(directory, []):
                key = _key_for(path.name, loaded.suffix)
                if key is None:
                    continue
                entries.pop(key, None)
            failed = False
            for path, document, signature in grouped_upserts.get(directory, []):
                key = _key_for(path.name, loaded.suffix)
                if key is None:
                    continue
                current = file_signature(path)
                if current != signature:
                    failed = True
                    break
                entries[key] = _make_entry(key, loaded.suffix, document, signature)
            if failed:
                continue
            _publish(directory, loaded.suffix, entries)


@dataclass
class _LoadedIndex:
    suffix: str
    entries: dict[str, dict[str, Any]]


def _existing_directory(directory: PathLike) -> Path:
    directory = Path(directory)
    if not directory.exists():
        raise FileNotFoundError(directory)
    if not is_directory(directory):
        raise NotADirectoryError(directory)
    return directory


def _dir_key(directory: Path) -> Path:
    return directory.resolve(strict=False)


def _index_activity(directory: Path) -> bool:
    index_file, stamp_file, lock_file = index_paths(directory)
    return index_file.is_file() or stamp_file.exists() or lock_file.exists()


def _stamp_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None


def _read_stamp_bytes(directory: Path) -> Optional[bytes]:
    try:
        return index_paths(directory)[1].read_bytes()
    except FileNotFoundError:
        return None


def _write_stamp_bytes(directory: Path, payload: bytes) -> None:
    atomic_write(index_paths(directory)[1], payload)


def _remove_stamp(directory: Path) -> None:
    durable_unlink(index_paths(directory)[1])


def _canonical(obj: Any) -> bytes:
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return text.encode("ascii")


def _generation(suffix: str, entries: list[dict[str, Any]]) -> str:
    body = _canonical({"version": INDEX_VERSION, "suffix": suffix, "entries": entries})
    return hashlib.sha256(body).hexdigest()


def _key_for(name: str, suffix: str) -> Optional[str]:
    if not name or name.startswith(".") or not name.endswith(suffix):
        return None
    key = name[: -len(suffix)]
    if not key:
        return None
    return key


def _any_relevant(documents: Sequence[Path], suffix: str) -> bool:
    return any(_key_for(path.name, suffix) is not None for path in documents)


def _make_entry(
    key: str,
    suffix: str,
    document: Mapping[str, Any],
    signature: Signature,
) -> dict[str, Any]:
    mtime_ns, ctime_ns, size, inode = signature
    return {
        "key": key,
        "name": f"{key}{suffix}",
        "mtime_ns": int(mtime_ns),
        "ctime_ns": int(ctime_ns),
        "size": int(size),
        "ino": int(inode),
        "document": copy.deepcopy(dict(document)),
    }


def _publish(directory: Path, suffix: str, entries: Mapping[str, dict[str, Any]]) -> str:
    ordered = [entries[key] for key in sorted(entries)]
    generation = _generation(suffix, ordered)
    envelope = {
        "version": INDEX_VERSION,
        "suffix": suffix,
        "generation": generation,
        "entries": ordered,
    }
    index_file, stamp_file, _lock_file = index_paths(directory)
    atomic_write(index_file, _canonical(envelope) + b"\n")
    atomic_write(stamp_file, (generation + "\n").encode("ascii"))
    return generation


def _copy_docs(docs: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    return {key: copy.deepcopy(dict(docs[key])) for key in sorted(docs)}


def _scan_signatures(directory: Path, suffix: str) -> dict[str, Signature]:
    found: dict[str, Signature] = {}
    if not is_directory(directory):
        return found
    with os.scandir(directory) as entries:
        listed = list(entries)
    for entry in listed:
        name = entry.name
        key = _key_for(name, suffix)
        if key is None:
            continue
        try:
            st = entry.stat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        found[key] = (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
    return found


def _load_object(path: Path, codec: Codec) -> dict[str, Any]:
    """Read one document, with the same empty-file and retry rules as ``FileMap``."""
    last: Optional[BaseException] = None
    for attempt in range(4):
        signature = file_signature(path)
        try:
            blob = path.read_bytes()
        except FileNotFoundError:
            if file_signature(path) is None:
                raise
            continue
        if blob == b"":
            raise EmptyFileError(f"{path} is empty")
        if file_signature(path) != signature:
            continue
        try:
            data = codec.load(blob)
        except Exception as exc:
            last = exc
            if attempt == 3:
                break
            time.sleep(0.002)
            continue
        if not isinstance(data, dict):
            raise DocumentError(
                f"{path} contains a {type(data).__name__}, not a JSON object"
            )
        return data
    raise DocumentError(f"{path} is not a JSON object") from last


def _entries_from_disk(
    directory: Path,
    suffix: str,
    codec: Codec,
) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    for key, signature in sorted(_scan_signatures(directory, suffix).items()):
        path = directory / f"{key}{suffix}"
        document = _load_object(path, codec)
        current = file_signature(path)
        if current != signature:
            current = file_signature(path)
            if current is None:
                continue
            document = _load_object(path, codec)
            signature = current
        entries[key] = _make_entry(key, suffix, document, signature)
    return entries


def _read_index(directory: Path) -> Optional[_LoadedIndex]:
    index_file = index_paths(directory)[0]
    try:
        blob = index_file.read_bytes()
    except OSError:
        return None
    try:
        data = json.loads(blob.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None
    parsed = _validated_entries(data)
    if parsed is None:
        return None
    suffix, entries = parsed
    return _LoadedIndex(suffix=suffix, entries=entries)


def _validated_entries(
    data: Any,
) -> Optional[tuple[str, dict[str, dict[str, Any]]]]:
    if not isinstance(data, dict) or data.get("version") != INDEX_VERSION:
        return None
    suffix = data.get("suffix")
    generation = data.get("generation")
    raw_entries = data.get("entries")
    if not isinstance(suffix, str) or not suffix.startswith("."):
        return None
    if not isinstance(generation, str) or not isinstance(raw_entries, list):
        return None
    entries: dict[str, dict[str, Any]] = {}
    ordered: list[dict[str, Any]] = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            return None
        key = entry.get("key")
        name = entry.get("name")
        document = entry.get("document")
        try:
            signature = (
                int(entry["mtime_ns"]),
                int(entry["ctime_ns"]),
                int(entry["size"]),
                int(entry["ino"]),
            )
        except (KeyError, TypeError, ValueError):
            return None
        if not isinstance(key, str) or not key or key in entries:
            return None
        if name != f"{key}{suffix}" or not isinstance(document, dict):
            return None
        normalized = _make_entry(key, suffix, document, signature)
        # Keep the signature we just checked, not a re-stat.
        entries[key] = normalized
        ordered.append(normalized)
    if _generation(suffix, ordered) != generation:
        return None
    return suffix, entries


def _fresh_index(directory: Path, suffix: str) -> Optional[dict[str, Any]]:
    index_file, stamp_file, _lock_file = index_paths(directory)
    if not index_file.is_file():
        return None
    for _ in range(4):
        index_sig = file_signature(index_file)
        stamp = _stamp_text(stamp_file)
        loaded = _read_index(directory)
        if file_signature(index_file) != index_sig or _stamp_text(stamp_file) != stamp:
            continue
        if loaded is None or stamp is None:
            return None
        if loaded.suffix != suffix:
            return None
        ordered = [loaded.entries[key] for key in sorted(loaded.entries)]
        generation = _generation(loaded.suffix, ordered)
        if stamp != generation:
            return None
        disk = _scan_signatures(directory, suffix)
        sigs = {
            key: (
                int(entry["mtime_ns"]),
                int(entry["ctime_ns"]),
                int(entry["size"]),
                int(entry["ino"]),
            )
            for key, entry in loaded.entries.items()
        }
        if disk != sigs:
            return None
        docs = {key: entry["document"] for key, entry in loaded.entries.items()}
        return {
            "docs": docs,
            "sigs": sigs,
            "generation": generation,
            "stamp": stamp,
            "index_sig": index_sig,
        }
    return None


def _fresh_failure(directory: Path, suffix: str) -> str:
    """Why ``_fresh_index`` rejected the index. Read-only."""
    index_file, stamp_file, _lock_file = index_paths(directory)
    if not index_file.is_file():
        return "missing"
    try:
        data = json.loads(index_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return "corrupt"
    if not isinstance(data, dict):
        return "corrupt"
    if data.get("version") != INDEX_VERSION:
        return "version"
    if data.get("suffix") != suffix:
        return "suffix"
    if _validated_entries(data) is None:
        return "corrupt"
    stamp = _stamp_text(stamp_file)
    if stamp is None or stamp != data.get("generation"):
        return "stamp"
    loaded = _validated_entries(data)
    assert loaded is not None
    _suffix, entries = loaded
    disk = _scan_signatures(directory, suffix)
    sigs = {
        key: (
            int(entry["mtime_ns"]),
            int(entry["ctime_ns"]),
            int(entry["size"]),
            int(entry["ino"]),
        )
        for key, entry in entries.items()
    }
    if set(disk) != set(sigs):
        return "names"
    for key, signature in sigs.items():
        if disk.get(key) != signature:
            return "signature"
    return "corrupt"


def main(argv: Optional[Sequence[str]] = None) -> int:
    """``python -m order_trees.index rebuild|verify DIRECTORY``."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(prog="order_trees.index")
    sub = parser.add_subparsers(dest="command", required=True)
    rebuild = sub.add_parser("rebuild", help="write a fresh index from the documents")
    rebuild.add_argument("directory")
    rebuild.add_argument("--suffix", default=".json")
    verify = sub.add_parser("verify", help="compare the index to the documents")
    verify.add_argument("directory")
    verify.add_argument("--suffix", default=".json")
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        if args.command == "rebuild":
            status = rebuild_index(args.directory, suffix=args.suffix)
            print(
                f"fresh documents={status.documents} generation={status.generation}"
            )
            return 0
        status = verify_index(args.directory, suffix=args.suffix)
    except (OSError, DocumentError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(
        f"{'fresh' if status.fresh else 'stale'} reason={status.reason} "
        f"documents={status.documents}"
    )
    return 0 if status.fresh else 1


if __name__ == "__main__":
    raise SystemExit(main())
