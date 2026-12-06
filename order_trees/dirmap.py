"""A dict whose keys are filenames in one directory.

``book["id"]`` is the document in ``id`` + the codec suffix (``.json`` by
default), as a ``FileMap``. Assigning ``book["id"] = {...}`` replaces that
file. Deleting the key removes the file.

Dotfiles, the lock file, temp files, and subdirectories are not keys.
Deleting a key removes the document and then its lock sidecar.

``batch`` holds the directory lock and writes each touched file once on a
clean exit. Field-level batches on one file are ``with folder[key].batch()``.
"""

from __future__ import annotations

import copy
import os
import stat
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional, Union

from order_trees.codec import Codec, JsonCodec
from order_trees.errors import Conflict
from order_trees.filemap import FileMap
from order_trees.index import (
    DocumentCache,
    IndexStatus,
    read_documents,
    rebuild_index,
    verify_index,
)
from order_trees.locking import FcntlLock, delete_document, prune_orphan_locks
from order_trees.reload import (
    entry_is_regular_file,
    file_signature,
    is_directory,
    is_regular_file,
)

_UNSEEN: Any = object()


def _check_key(key: object) -> str:
    if not isinstance(key, str) or not key or key in {".", ".."}:
        raise ValueError(f"invalid filename key {key!r}")
    if "/" in key or "\\" in key or key.startswith("."):
        raise ValueError(f"invalid filename key {key!r}")
    return key


class DirMap(MutableMapping[str, FileMap]):
    """Directory of documents. The key is the filename without the suffix.

    The constructor matches ``FileMap``: a path, a codec, and generic options.
    ``suffix`` defaults to the codec's ``suffix`` attribute or ``.json``.
    ``lock`` is an optional lock shared by every file. The default is one
    fcntl lock per file, so two writers updating different keys do not block
    each other. ``batch`` also takes a directory lock so two batches cannot
    interleave.
    """

    def __init__(
        self,
        target: Union[str, os.PathLike[str]],
        codec: Optional[Codec] = None,
        *,
        reload: Any = None,
        lock: Any = None,
        suffix: Optional[str] = None,
        write_through: bool = True,
        on_remove: Optional[Callable[[str, Optional[dict[str, Any]]], None]] = None,
    ) -> None:
        self.path = Path(target)
        try:
            mode = self.path.stat().st_mode
        except FileNotFoundError:
            mode = None
        if mode is not None and not stat.S_ISDIR(mode):
            raise NotADirectoryError(self.path)
        self._codec = codec if codec is not None else JsonCodec()
        self._reload_spec = reload
        self._shared_lock = lock
        self._write_through = write_through
        chosen = suffix if suffix is not None else getattr(self._codec, "suffix", ".json")
        if not isinstance(chosen, str) or not chosen:
            raise ValueError("suffix must be a non-empty string")
        self._suffix = chosen if chosen.startswith(".") else "." + chosen
        self._maps: dict[str, FileMap] = {}
        self._keys: set[str] = set()
        self._seen: set[str] = set()
        self._last_doc: dict[str, dict[str, Any]] = {}
        self._on_remove = on_remove
        self._dir_sig: Any = _UNSEEN
        self._batch_depth = 0
        self._deferred: dict[str, FileMap] = {}
        self._pending_deletes: set[str] = set()
        self._dir_lock = FcntlLock(self.path / ".order_trees.lock")
        self._document_cache = DocumentCache()

    def close(self) -> None:
        for fm in self._maps.values():
            fm.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            return None

    def _filename(self, key: str) -> str:
        return f"{key}{self._suffix}"

    def _file_path(self, key: str) -> Path:
        return self.path / self._filename(key)

    def _scan(self) -> None:
        signature = file_signature(self.path)
        if signature == self._dir_sig:
            return
        keys: set[str] = set()
        if is_directory(self.path):
            with os.scandir(self.path) as entries:
                for entry in entries:
                    name = entry.name
                    if name.startswith(".") or not name.endswith(self._suffix):
                        continue
                    if not entry_is_regular_file(entry):
                        continue
                    keys.add(name[: -len(self._suffix)])
        if self._batch_depth:
            keys -= self._pending_deletes
            keys.update(self._deferred)
        self._keys = keys
        self._dir_sig = signature

    def _open(self, key: str) -> FileMap:
        fm = self._maps.get(key)
        if fm is None:
            fm = FileMap(
                self._file_path(key),
                self._codec,
                reload=self._reload_spec,
                lock=self._shared_lock,
                write_through=self._write_through,
            )
            self._maps[key] = fm
        return fm

    def _defer(self, key: str, fm: FileMap) -> None:
        if self._batch_depth and key not in self._deferred:
            fm.begin_deferred()
            self._deferred[key] = fm

    def __getitem__(self, key: str) -> FileMap:
        key = _check_key(key)
        if self._batch_depth and key in self._pending_deletes:
            raise KeyError(key)
        path = self._file_path(key)
        deferred = (
            self._batch_depth
            and key in self._deferred
            and key not in self._pending_deletes
        )
        if not is_regular_file(path) and not deferred:
            self._forget(key, notice=True)
            raise KeyError(key)
        fm = self._open(key)
        self._seen.add(key)
        if self._on_remove is not None and is_regular_file(path):
            try:
                self._last_doc[key] = fm.to_dict()
            except Exception:
                pass
        if self._batch_depth:
            self._defer(key, fm)
        return fm

    def __setitem__(self, key: str, value: Mapping[Any, Any]) -> None:
        key = _check_key(key)
        if not isinstance(value, Mapping):
            raise TypeError("DirMap values are JSON objects (mappings)")
        fm = self._open(key)
        path = self._file_path(key)
        if self._batch_depth:
            self._pending_deletes.discard(key)
            self._defer(key, fm)
            fm.replace(value)
            self._seen.add(key)
            self._keys.add(key)
            if self._on_remove is not None:
                self._last_doc[key] = copy.deepcopy(dict(value))
            return
        if is_regular_file(path):
            fm.replace(value)
        else:
            try:
                fm.create(value)
            except FileExistsError:
                fm.replace(value)
        self._seen.add(key)
        self._keys.add(key)
        if self._on_remove is not None:
            self._last_doc[key] = fm.to_dict()
        self._dir_sig = _UNSEEN

    def __delitem__(self, key: str) -> None:
        key = _check_key(key)
        path = self._file_path(key)
        deferred = self._batch_depth and key in self._deferred
        if not is_regular_file(path) and not deferred and key not in self._pending_deletes:
            self._forget(key, notice=True)
            raise KeyError(key)
        if self._batch_depth:
            fm = self._maps.get(key)
            if fm is not None:
                self._defer(key, fm)
            self._pending_deletes.add(key)
            self._keys.discard(key)
            return
        self._remove_key(key)

    def pop(self, key: str, default: Any = _UNSEEN) -> Any:
        key = _check_key(key)
        path = self._file_path(key)
        if not is_regular_file(path):
            self._forget(key, notice=True)
            if default is _UNSEEN:
                raise KeyError(key)
            return default
        fm = self._open(key)
        document = fm.to_dict()
        self._remove_key(key, last=document)
        return document

    def __iter__(self) -> Iterator[str]:
        keys = self._live_keys()
        self._notice_missing(set(keys))
        for key in keys:
            self._seen.add(key)
        return iter(keys)

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        try:
            checked = _check_key(key)
        except ValueError:
            return False
        if self._batch_depth and checked in self._pending_deletes:
            if checked in self._seen:
                self._forget(checked, notice=False)
            return False
        deferred = (
            self._batch_depth
            and checked in self._deferred
            and checked not in self._pending_deletes
        )
        if deferred or is_regular_file(self._file_path(checked)):
            self._seen.add(checked)
            return True
        if checked in self._seen:
            self._forget(checked, notice=True)
        return False

    def __repr__(self) -> str:
        return f"DirMap({str(self.path)!r}, keys={sorted(self)})"

    @contextmanager
    def batch(self) -> Iterator["DirMap"]:
        """Hold the directory lock. Write each touched file once on success.

        An exception leaves the files unchanged and drops the deferred edits.
        """
        if self._batch_depth:
            self._batch_depth += 1
            try:
                yield self
            finally:
                self._batch_depth -= 1
            return
        self._dir_lock.__enter__()
        self._batch_depth = 1
        self._deferred = {}
        self._pending_deletes = set()
        try:
            yield self
            self._commit_batch()
        except BaseException:
            self._rollback_batch()
            raise
        finally:
            self._batch_depth = 0
            self._deferred = {}
            self._pending_deletes = set()
            self._dir_sig = _UNSEEN
            self._dir_lock.__exit__(None, None, None)

    def _commit_batch(self) -> None:
        deletes = set(self._pending_deletes)
        writers = [
            (key, fm) for key, fm in self._deferred.items() if key not in deletes
        ]
        if any(fm.conflicts_with_batch() for _, fm in writers):
            self._rollback_batch()
            raise Conflict("a file changed during the directory batch")
        for _, fm in writers:
            fm.commit_deferred()
        for key in deletes:
            self._remove_key(key)

    def _rollback_batch(self) -> None:
        for fm in self._deferred.values():
            fm.rollback_deferred()
        self._dir_sig = _UNSEEN

    def _live_keys(self) -> list[str]:
        found: set[str] = set()
        if is_directory(self.path):
            with os.scandir(self.path) as entries:
                for entry in entries:
                    name = entry.name
                    if name.startswith(".") or not name.endswith(self._suffix):
                        continue
                    if not entry_is_regular_file(entry):
                        continue
                    found.add(name[: -len(self._suffix)])
        if self._batch_depth:
            found -= self._pending_deletes
            found.update(
                key for key in self._deferred if key not in self._pending_deletes
            )
        return sorted(found)

    def _notice_missing(self, present: set[str]) -> None:
        gone = [
            key
            for key in list(self._seen)
            if key not in present and key not in self._pending_deletes
        ]
        for key in gone:
            self._forget(key, notice=True)

    def _forget(self, key: str, *, notice: bool) -> None:
        was_seen = key in self._seen
        self._seen.discard(key)
        last = self._last_doc.pop(key, None)
        if not notice or self._on_remove is None or not was_seen:
            return
        payload = copy.deepcopy(last) if isinstance(last, dict) else None
        self._on_remove(key, payload)

    def _remove_key(self, key: str, last: Optional[dict[str, Any]] = None) -> None:
        if last is None and self._on_remove is not None:
            fm = self._maps.get(key)
            if fm is not None and fm.exists:
                try:
                    last = fm.to_dict()
                except Exception:
                    last = self._last_doc.get(key)
            else:
                last = self._last_doc.get(key)
        path = self._file_path(key)
        fm = self._maps.pop(key, None)
        try:
            if fm is not None:
                fm.remove()
            elif self._shared_lock is not None:
                with self._shared_lock:
                    delete_document(path)
            else:
                delete_document(path)
        finally:
            if fm is not None:
                fm.close()
        self._keys.discard(key)
        self._seen.discard(key)
        self._last_doc.pop(key, None)
        self._dir_sig = _UNSEEN
        if self._on_remove is not None:
            payload = copy.deepcopy(last) if isinstance(last, dict) else None
            self._on_remove(key, payload)

    def documents(self) -> dict[str, dict[str, Any]]:
        """Plain copy of every document in this directory.

        Uses the directory index when it is fresh and reads each file when
        the index is missing or stale. Does not create or repair an index.
        Inside ``batch``, uncommitted edits are included and pending deletes
        are omitted. The result is not a ``FileMap``.
        """
        docs = read_documents(
            self.path,
            suffix=self._suffix,
            codec=self._codec,
            cache=self._document_cache,
        )
        if not self._batch_depth:
            return docs
        for key in self._pending_deletes:
            docs.pop(key, None)
        for key, fm in self._deferred.items():
            if key not in self._pending_deletes:
                docs[key] = fm.to_dict()
        return docs

    def rebuild_index(self) -> IndexStatus:
        """Write a fresh index for this directory. See ``rebuild_index``."""
        self._document_cache = DocumentCache()
        return rebuild_index(self.path, suffix=self._suffix, codec=self._codec)

    def verify_index(self) -> IndexStatus:
        """Compare the index to the files. Does not write."""
        return verify_index(self.path, suffix=self._suffix, codec=self._codec)

    def prune_orphan_locks(self) -> list[Path]:
        """Remove lock sidecars here whose document file is gone.

        A sidecar another process holds is left in place. The directory
        lock used by ``batch`` is not a document sidecar and is kept.
        Returns the removed paths, sorted by filename.
        """
        return prune_orphan_locks(self.path, suffix=self._suffix)

    def _unlink(self, key: str) -> None:
        self._remove_key(key)
