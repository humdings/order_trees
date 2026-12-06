"""Cross-process locks, and the lifecycle of a lock sidecar.

``FcntlLock`` is an ``flock`` on a lock file, plus a thread lock so two
threads in one process exclude each other. The same thread can enter the
lock again on that same object. A second file descriptor in this process
does not reenter: ``flock`` on it blocks or fails. The lock file is not
the document. Documents are replaced by rename, which would drop a lock
held on the document itself.

Lock sidecar protocol
---------------------
The sidecar for a document is ``.{filename}.lock`` in the same directory
(``lock_path_for``). Cooperating writers and a library delete all use it.

Every acquire keeps the lock only when the open file description still
names the directory entry (``fstat`` inode and device match ``stat`` of
the path). If the entry was unlinked or replaced while the caller waited,
the descriptor is closed and the acquire is retried. A waiter blocked on
an unlinked sidecar therefore does not treat that stale inode as exclusion
against a new sidecar.

``delete_document`` removes a document and then its sidecar:

1. Take the sidecar lock. Pass the document's own ``FcntlLock`` when this
   process may already hold it, so the take reenters instead of opening a
   second descriptor.
2. While the lock is held, unlink the document and fsync the directory.
   A missing document is not an error.
3. Unlink the sidecar before the lock is released, and only if the path
   still names the inode we hold. Then fsync the directory and release.
   The lock was on an inode that no longer has a name.
4. Do not unlink the sidecar again. A writer that arrives after step 3
   creates a new inode, locks that, and may create the document. This
   delete does not remove that new pair.

Unlinking the sidecar after the release would let a writer lock the old
name and recreate the document, and the late unlink would remove that
sidecar from under them. Another process could then lock a third inode
and write at the same time.

An outside ``rm`` of the document does not take the lock and does not
remove the sidecar. ``prune_orphan_locks`` removes sidecars whose
document is no longer a regular file. It uses a non-blocking acquire and
skips any sidecar that is currently held, including one held on another
descriptor in this process. The directory lock ``.order_trees.lock`` is
not a document sidecar and is left in place.

``transfer_document`` is the same critical section for a library move:
the source sidecar is held across the move, then dropped once the source
path is no longer a regular file.

A directory index, when one is present, is updated inside that same hold.
The stamp is cleared before the document changes and published after. See
``order_trees.index``. Pruning does not remove the index, its stamp, or
its lock: those names are not document sidecars.
"""

from __future__ import annotations

import errno
import fcntl
import os
import shutil
import stat
import threading
from pathlib import Path
from types import TracebackType
from typing import Any, Optional

from order_trees.atomic import durable_unlink, fsync_directory


def _is_regular_file(path: Path) -> bool:
    """True when *path* is a regular file. Absence is false.

    Other ``stat`` errors, including ``PermissionError``, propagate.
    """
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return False
    return stat.S_ISREG(mode)


def _fd_names_path(fd: int, path: Path) -> bool:
    """True when *fd* is the directory entry at *path*."""
    try:
        st_path = os.stat(path)
    except FileNotFoundError:
        return False
    st_fd = os.fstat(fd)
    return st_fd.st_ino == st_path.st_ino and st_fd.st_dev == st_path.st_dev


def _paths_match(left: Path, right: Path) -> bool:
    if left == right:
        return True
    try:
        return left.resolve(strict=False) == right.resolve(strict=False)
    except OSError:
        return False


def _normalize_suffix(suffix: str) -> str:
    if (
        not isinstance(suffix, str)
        or not suffix
        or suffix in {".", ".."}
        or "/" in suffix
        or "\\" in suffix
    ):
        raise ValueError("suffix must be a non-empty string")
    if not suffix.startswith("."):
        suffix = "." + suffix
    return suffix


class FcntlLock:
    """Advisory exclusive lock shared by every process that opens this path.

    ``acquire(blocking=False)`` returns false when the lock is held, or
    when the directory entry keeps changing and a short non-blocking retry
    cannot claim the inode that the path currently names.
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._local = threading.RLock()
        self._fd: Optional[int] = None
        self._depth = 0

    def __enter__(self) -> "FcntlLock":
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc: Optional[BaseException],
        tb: Optional[TracebackType],
    ) -> None:
        self.release()

    def acquire(self, *, blocking: bool = True) -> bool:
        """Take the lock. Reenters when this thread already holds this object.

        A blocking acquire retries until the descriptor names the path.
        A non-blocking acquire returns false instead of waiting.
        """
        if not self._local.acquire(blocking=blocking):
            return False
        try:
            if self._depth == 0:
                if not self._acquire_fd(blocking=blocking):
                    self._local.release()
                    return False
            self._depth += 1
        except BaseException:
            self._local.release()
            raise
        return True

    def release(self) -> None:
        """Drop one level. The last level unlocks and closes the descriptor."""
        if self._depth <= 0:
            raise RuntimeError("lock is not held")
        try:
            self._depth -= 1
            if self._depth == 0 and self._fd is not None:
                fd = self._fd
                self._fd = None
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
        finally:
            self._local.release()

    def holds_entry(self) -> bool:
        """True when the held descriptor is still the directory entry."""
        if self._fd is None or self._depth <= 0:
            return False
        return _fd_names_path(self._fd, self.path)

    def is_sidecar_for(self, document: Path | str) -> bool:
        """True when this lock is the sidecar for *document*."""
        return _paths_match(self.path, lock_path_for(Path(document)))

    def unlink_while_held(self) -> bool:
        """Unlink this lock's path if it still names the inode we hold.

        The flock stays held until ``release``. Returns true when the name
        was removed.
        """
        if self._fd is None or self._depth <= 0:
            raise RuntimeError("lock is not held")
        if not _fd_names_path(self._fd, self.path):
            return False
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            return False
        fsync_directory(self.path.parent)
        return True

    def _acquire_fd(self, *, blocking: bool) -> bool:
        flags = fcntl.LOCK_EX
        if not blocking:
            flags |= fcntl.LOCK_NB
        open_flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_CLOEXEC"):
            open_flags |= os.O_CLOEXEC
        attempts = 0
        limit = None if blocking else 8
        while limit is None or attempts < limit:
            attempts += 1
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, open_flags, 0o644)
            locked = False
            try:
                try:
                    fcntl.flock(fd, flags)
                except BlockingIOError:
                    return False
                except OSError as exc:
                    if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                        return False
                    raise
                locked = True
                if _fd_names_path(fd, self.path):
                    self._fd = fd
                    return True
            finally:
                if self._fd != fd:
                    if locked:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_UN)
                        except OSError:
                            pass
                    os.close(fd)
        return False


class NullLock:
    """No-op lock. Cooperating writers will not exclude each other."""

    def __enter__(self) -> "NullLock":
        return self

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc: Optional[BaseException],
        tb: Optional[TracebackType],
    ) -> None:
        return None


def lock_path_for(document: Path) -> Path:
    """Lock file sitting next to *document*, ignored by directory scans."""
    return document.parent / f".{document.name}.lock"


def delete_document(path: Path | str, *, lock: Optional[FcntlLock] = None) -> None:
    """Remove *path* and its lock sidecar.

    The sidecar lock is held across the data unlink, then the sidecar is
    unlinked before that lock is released. See the module docstring for
    the race this ordering closes. *lock*, when given, must be the sidecar
    lock for *path* so a caller that already holds it reenters.
    """
    path = Path(path)
    sidecar = lock_path_for(path)
    if lock is None:
        lock = FcntlLock(sidecar)
    elif not isinstance(lock, FcntlLock) or not _paths_match(Path(lock.path), sidecar):
        raise ValueError(f"lock is not the sidecar for {path}")
    from order_trees.index import IndexTransaction

    for _ in range(64):
        lock.acquire()
        txn = IndexTransaction([path])
        previous: dict[Path, bytes | None] = {}
        activated = False
        removed = False
        try:
            if not lock.holds_entry():
                continue
            previous = txn.activate()
            activated = True
            durable_unlink(path)
            removed = True
            txn.finish(removals=[path])
            lock.unlink_while_held()
            return
        except Exception:
            if activated and not removed:
                txn.abort(previous)
            raise
        finally:
            txn.close()
            lock.release()
    raise OSError(f"could not delete {path}: the lock sidecar kept changing")


def unlink_orphan_lock(document: Path | str, *, blocking: bool = True) -> bool:
    """Remove the sidecar for *document* when that document is not a file.

    Returns true when the sidecar name was removed. A non-blocking call
    returns false if the sidecar is held. If *document* is a regular file
    once the lock is held, the sidecar is left in place.
    """
    document = Path(document)
    if _is_regular_file(document):
        return False
    lock = FcntlLock(lock_path_for(document))
    attempts = 64 if blocking else 4
    for _ in range(attempts):
        if _is_regular_file(document):
            return False
        if not lock.acquire(blocking=blocking):
            return False
        try:
            if not lock.holds_entry():
                continue
            if _is_regular_file(document):
                return False
            return lock.unlink_while_held()
        finally:
            lock.release()
    return False


def prune_orphan_locks(
    directory: Path | str,
    *,
    suffix: str = ".json",
) -> list[Path]:
    """Remove lock sidecars in *directory* whose document is gone.

    A sidecar is ``.{name}.lock`` next to a document named ``name``, and
    ``name`` must end with *suffix*. The directory lock
    ``.order_trees.lock`` does not match that shape and is kept. A sidecar
    that another holder has, including this process on a different lock
    object, is skipped (non-blocking acquire). Returns the removed paths,
    sorted by filename.
    """
    directory = Path(directory)
    suffix = _normalize_suffix(suffix)
    try:
        mode = directory.stat().st_mode
    except FileNotFoundError:
        return []
    if not stat.S_ISDIR(mode):
        raise NotADirectoryError(directory)
    tail = ".lock"
    removed: list[Path] = []
    with os.scandir(directory) as entries:
        names = [entry.name for entry in entries if entry.is_file(follow_symlinks=False)]
    for name in names:
        if not name.startswith(".") or not name.endswith(tail):
            continue
        data_name = name[1 : -len(tail)]
        if not data_name.endswith(suffix) or data_name.startswith("."):
            continue
        data_path = directory / data_name
        if _is_regular_file(data_path):
            continue
        if unlink_orphan_lock(data_path, blocking=False):
            removed.append(directory / name)
    removed.sort(key=lambda item: item.name)
    return removed


def transfer_document(
    src: Path | str,
    dest: Path | str,
    *,
    lock: Optional[FcntlLock] = None,
) -> None:
    """Move *src* to *dest* and drop *src*'s lock sidecar.

    The sidecar is held across the move. It is removed, still held, once
    *src* is no longer a regular file. A missing source is not an error.
    *lock* is an extra exclusion held first when it is not itself the
    sidecar; when it is the sidecar, it is reused so this process reenters.
    """
    src = Path(src)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    sidecar = lock_path_for(src)
    if isinstance(lock, FcntlLock) and _paths_match(Path(lock.path), sidecar):
        _move_and_drop(src, dest, lock)
        return
    if lock is not None:
        with lock:
            _move_and_drop(src, dest, FcntlLock(sidecar))
        return
    _move_and_drop(src, dest, FcntlLock(sidecar))


def _move_and_drop(src: Path, dest: Path, lock: FcntlLock) -> None:
    from order_trees.codec import JsonCodec
    from order_trees.errors import DocumentError
    from order_trees.index import IndexTransaction, _load_object
    from order_trees.reload import file_signature

    with lock:
        txn = IndexTransaction([src, dest])
        previous: dict[Path, bytes | None] = {}
        activated = False
        try:
            previous = txn.activate()
            activated = True
            try:
                shutil.move(os.fspath(src), os.fspath(dest))
            except FileNotFoundError:
                pass
            if _is_regular_file(src):
                txn.abort(previous)
                return
            upserts: list[tuple[Path, dict[str, Any], tuple[int, int, int, int]]] = []
            abandon: list[Path] = []
            if txn.is_live(dest.parent):
                signature = file_signature(dest) if _is_regular_file(dest) else None
                document: dict[str, Any] | None
                try:
                    document = (
                        _load_object(dest, JsonCodec(impl="stdlib"))
                        if signature is not None
                        else None
                    )
                except (OSError, DocumentError):
                    document = None
                    signature = None
                if document is None or signature is None:
                    abandon.append(dest.parent)
                else:
                    upserts.append((dest, document, signature))
            txn.finish(upserts=upserts, removals=[src], abandon=abandon)
            lock.unlink_while_held()
        except Exception:
            if activated and _is_regular_file(src):
                txn.abort(previous)
            elif activated and not _is_regular_file(src):
                try:
                    lock.unlink_while_held()
                except Exception:
                    pass
            raise
        finally:
            txn.close()
