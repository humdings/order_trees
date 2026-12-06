# File disappearance protocol

This is the behavior when a mapped file is removed, renamed, or replaced at the same path. Every item below is agreed. The library follows it.

Examples use a directory mapping `records` and documents shaped like `{"label": "alpha", "count": 3}`. `a.json` is the file for key `"a"`.

`Gone` will be an exception in `order_trees.errors`, a subclass of `KeyError`. Its message includes the path. `Conflict`, `EmptyFileError` (`DocumentError`), and `DocumentError` are the other errors named below.

## Summary

A missing file drops out of a directory map on the next membership check. There is no tombstone. Lookup raises `KeyError` and `get` returns `None`. A held file map for that path has `document is None` and raises `Gone` on read. Writes do not recreate it. `FileMap.create` and a directory-map assignment are the explicit recreates.

`mv a.json b.json` drops `"a"` and adds `"b"`. The held `"a"` object is gone. An overwrite or a move onto `a.json` keeps `"a"` and the held object loads the new bytes. Membership stats the disk on every check, so a directory mtime cache cannot lag.

A `batch` that loaded a file an outsider then changed or removed raises `Conflict` and leaves that disk state. The race should be rare. Library writes are a temp file and an atomic rename. Non-empty partial or invalid JSON is retried a few times, then `DocumentError`. A zero-byte file raises `EmptyFileError` immediately. Bytes `{}` are a real empty document. The library writes an empty map as `{}`.

`DirMap.pop` deletes the file and returns a plain dict. `FileMap.pop` removes one field and writes the document. Legacy cache objects follow the gone rule. Advisory locks coordinate library users only. Outside edits are detected, not blocked. An optional `on_remove(key, last_document_or_None)` runs once when a directory map notices a key is gone. The default is no callback.

A library delete (`del records[key]`, `DirMap.pop`, a batch commit that deletes a key, or `FileMap.remove`) also removes the lock sidecar. The sidecar stays locked until the document is unlinked, and the sidecar itself is unlinked before that lock is released. An outside `rm` does not remove the sidecar. `prune_orphan_locks` deletes sidecars whose document is gone and skips any sidecar that is currently held. A directory index, when one exists, is updated in that same hold (rule 16).

## Agreed

### 1. A missing file is an implicit delete from the directory map

There is no tombstone and no placeholder file.

If `records/a.json` is not a file, then on the next membership check:

- `"a" in records` is false
- `"a"` is absent from `keys()`, iteration, and `len`
- `records["a"]` raises `KeyError` (the builtin, not `Gone`)
- `records.get("a")` is `None`

The check is the next lookup, `in`, iteration, or `len`. There is no hook that runs at the moment an outside `rm` happens. A caller that does not touch the map cannot observe the delete.

This is the same outcome when this process deletes the key (`del records["a"]`) and when another process or a shell removes the file. After either one, a key that was already opened is not a member. The map must not answer the lookup from its cache.

Tests, not implemented:

- `tests/test_dirmap.py::test_external_rm_drops_key` — after `rm records/a.json`, the four checks above hold, and no tombstone file is left behind.
- `tests/test_dirmap.py::test_delete_through_map_matches_external_rm` — `del records["a"]` has the same membership result as the external `rm`.
- `tests/test_dirmap.py::test_other_process_delete_drops_key` — a second process removes the file; the first map sees the same membership result on its next check.
- `tests/test_dirmap.py::test_opened_key_is_not_cached_as_a_member` — the key was already returned by `records["a"]`, then the file is removed; the next `records["a"]` still raises `KeyError`.

### 2. A held file map reports that it is gone

`FileMap.exists` and `FileMap.gone` are properties. Each read stats the path.

- `exists` is true when the path is a regular file.
- `gone` is the opposite of `exists`.

`FileMap.document` is `None` when `gone` is true. When the path is a file, `document` is a plain dict copy of that document (`to_dict()`).

While `gone` is true, reads raise `Gone`:

- `__getitem__`, `__contains__`, `__iter__`, `__len__`, `to_dict`
- `get` is overridden so it raises `Gone` instead of returning the default. `None` from `get` means "this live document has no such field" (or the caller-supplied default). It does not mean the file is missing.
- a nested proxy read raises `Gone` as well

`bool(mapping)` is false when `gone` is true. It is also false for a live empty document `{}`. `bool` is not an existence test. Callers use `exists` or `gone`.

`gone` is the state of the path at this call, not a sticky flag. A missing path is gone. The same object does not keep the last document in memory for later reads.

A closed inotify watch is not a special error. After `del records["a"]` with `reload="inotify"`, reads on the held object raise `Gone`, not `OSError`.

Tests, not implemented:

- `tests/test_filemap.py::test_held_map_document_is_none_after_rm` — hold `records["a"]`, `rm` the file, then `gone` is true, `exists` is false, and `document` is `None`.
- `tests/test_filemap.py::test_gone_reads_raise_gone` — `__getitem__`, `get`, iteration, `len`, `in`, and `to_dict` raise `Gone`. `Gone` is a `KeyError`.
- `tests/test_filemap.py::test_bool_is_not_existence` — `bool` is false for a gone map and for a live `{}`; `exists` distinguishes them.
- `tests/test_filemap.py::test_standalone_filemap_goes_gone` — the same reads on `FileMap("state.json")` after `rm`.
- `tests/test_filemap.py::test_gone_under_stat_and_inotify` — parametrized over `reload="stat"` and `reload="inotify"`, including a held object whose watch was closed by `del` on the directory map.
- `tests/test_filemap.py::test_gone_is_not_sticky_if_the_path_returns` — after the path is a file again, `gone` is false and reads load that file. See `create` below for who is allowed to create it.

### 3. Writes to a gone file raise, except an explicit create

While the path is not a file, these raise `Gone` and leave the path absent:

- `__setitem__`, `__delitem__`, `update`, `pop`, `clear`, `setdefault`, `replace`, `modify`
- `batch`, when the path is already absent as the block is entered
- a nested proxy write
- `write_memory`

A file that was loaded for `batch` and then edited or removed before commit is rule 7. That commit does not recreate the file.

The explicit recreate on a file map is `FileMap.create(document)`:

- `document` is a mapping, with the same key rules as any other write.
- Under the file lock, if the path is already a file, raise `FileExistsError` and do not change it.
- If the path is absent, write `document` and the same object is live: `gone` is false and reads return `document`.

`DirMap.__setitem__(key, document)` is the explicit create for a directory key. It writes that file even when the key was missing. It does not raise `Gone`. If the cached file map for that key was gone, the assignment is the recreate: that object is live and shows `document`.

A write that finds the path already present is a normal update of that file (someone else created it). It is not `create`, and it must not treat the path as empty just because this object last saw it missing.

Tests, not implemented:

- `tests/test_filemap.py::test_item_write_on_gone_map_does_not_create_the_file` — `__setitem__`, `replace`, `update`, `modify`, and a nested write raise `Gone`, and the path is still absent.
- `tests/test_filemap.py::test_batch_on_gone_map_raises` — entering `batch` raises `Gone` and does not create the file.
- `tests/test_filemap.py::test_create_writes_only_when_absent` — `create({"label": "beta"})` writes that document and clears `gone`; a second `create` raises `FileExistsError` and the file is unchanged.
- `tests/test_dirmap.py::test_assignment_recreates_a_missing_key` — after `rm`, `records["a"] = {"label": "beta"}` creates the file, the key is a member, and a held file map for `"a"` reads `beta`.
- `tests/test_filemap.py::test_write_does_not_clobber_a_file_created_by_someone_else` — the path is recreated underneath a gone object; the next item write updates that file and keeps keys the write did not set.

### 4. A rename is a delete of the old key and a new key

`mv records/a.json records/b.json` is an implicit delete of `"a"` plus the appearance of `"b"`.

- `"a"` fails the membership checks in rule 1.
- `"b"` is a member. Its document is the moved bytes.
- The file map that was handed out for `"a"` is gone. It stays bound to `a.json` and does not follow the file to `b.json`.
- `"b"` is a different object from the held `"a"` map.

Tests, not implemented:

- `tests/test_dirmap.py::test_rename_drops_old_key_and_adds_new_key` — after `mv a.json b.json`, `"a"` is not a member, `"b"` is, and `records["b"]["label"]` is the value that was in `a`.
- `tests/test_filemap.py::test_held_map_goes_gone_on_rename` — the object previously returned for `"a"` has `document is None` and raises `Gone` on read. It is not `records["b"]`.

### 5. A replacement at the same path loads the new bytes

If `a.json` is replaced and the path is still `a.json`, the held file map for `"a"` loads the new document on its next read. That includes a shell overwrite and `mv other.json records/a.json` (the inode may change).

- `"a"` stays a member. The held object stays bound to `a.json`. It does not go gone.
- `held["label"]`, iteration, and `document` are the bytes now in that file.
- A nested proxy reads those bytes on its next use.
- There is no generation counter.

This is not rule 4. `mv a.json b.json` removes `a`. `mv other.json a.json` keeps `a` and changes its contents.

Tests, not implemented:

- `tests/test_filemap.py::test_overwrite_reloads_held_map` — overwrite `a.json` with a new document; the same held object reads the new `label` under `reload="stat"` and `reload="inotify"`. `"a"` is still a member.
- `tests/test_filemap.py::test_mv_onto_path_reloads_held_map` — `mv` a different file onto `a.json`; the held object reads that file's document, including when the inode changes.
- `tests/test_dirmap.py::test_same_path_replacement_keeps_the_key` — after either replacement, `"a" in records` is true and `records["a"]` is the held object.

### 6. Membership matches the disk on every check

A directory signature of `(mtime_ns, ctime_ns, size, inode)` is not enough to decide the key set. On some filesystems that tuple does not move when a child is added or removed inside one timestamp tick, and a cache keyed only on it lags the disk.

Every membership operation checks the filesystem on that call:

- `"k" in records` and `records["k"]` stat `k` plus the suffix. The key is a member only if that path is a regular file.
- Iteration and `len` read the directory and keep names that are regular files with the map's suffix, skipping dotfiles, the lock file, and directories, as today.
- An internal cache of names is not an answer. It may be a hint only if the keys reported on this call are exactly the files present now.

A delete and a create in the same timestamp tick are visible on the next check. A new file shows up. A removed file drops out.

Tests, not implemented:

- `tests/test_dirmap.py::test_delete_in_one_timestamp_tick_drops_the_key` — write the file, read the directory signature, remove the file before that signature would change, then `in`, iteration, and `len` omit the key.
- `tests/test_dirmap.py::test_create_in_one_timestamp_tick_adds_the_key` — the same setup, then add `b.json` before the directory signature changes; iteration includes `"b"`.
- `tests/test_dirmap.py::test_contains_stats_the_file` — `"a" in records` is false when `a.json` is absent even if a previous scan cached `"a"`.

### 7. A batch commit loses to an outside edit

This race should be rare. Two library users already exclude each other with the file lock. The case that remains is an outside program, treated as a person editing or removing the file, changing the path after `batch` has loaded it.

`batch` records the inode and `mtime_ns` from that load. On commit, if the inode differs, `mtime_ns` differs, or the file is gone, raise `Conflict` (`order_trees.errors.Conflict`) and do not write. The outside version wins:

- The bytes on disk are left as they are. A removal stays a removal. The batch does not merge its keys onto the new file and does not recreate a deleted file.
- Edits made inside the block are discarded. After the exception, a read follows the disk: the outside document, or `Gone` if the path is absent.

Item assignment outside `batch` is not this rule.

`DirMap.batch` uses the same check for every file it would write. If any of those files conflicts, the commit raises `Conflict` before writing any of them.

Test, not implemented:

- `tests/test_filemap.py::test_batch_commit_raises_when_the_file_changed` — inside `batch`, an outside overwrite changes inode or `mtime_ns`, and an outside `rm` removes the file. Commit raises `Conflict`. The overwrite is still the file's bytes. The removed path is still absent.

### 8. Writes are atomic, and a bad read is an error

A library write goes to a temp file in the same directory, fsyncs it, renames it over the target, then fsyncs the directory. A crash before the rename leaves the previous file in place.

Documents are small. A reader that sees partial or invalid JSON retries a few times, with a short pause between tries, so it can catch the file just as a rename lands. If the bytes are still not a JSON object after those tries, the read raises `DocumentError`. It does not install `{}` or any other stand-in document.

A missing path is rule 2 (`Gone`), not an invalid document and not `{}`. A zero-byte file is rule 9: it raises `EmptyFileError` on the first read, with no retries. Non-empty partial or invalid JSON is what this rule retries.

Tests, not implemented:

- `tests/test_filemap.py::test_write_is_temp_file_then_atomic_rename` — a write renames a temp file in the same directory over the target, and fsyncs the file before the rename and the directory after it.
- `tests/test_filemap.py::test_invalid_json_raises_after_retries` — a partial or invalid payload still fails after the short retries, the error is `DocumentError`, and the map's document is not `{}`.

### 9. `{}` is an empty document, and a missing file is not

A file whose bytes are `{}` is a live empty document. `gone` is false, `document == {}`, and `bool` is false because the document is empty. In a directory map the key is a member. Lookup returns that empty document. It does not raise `KeyError`.

A missing path is the other case. The directory key is not a member (`KeyError` on lookup, `get` is `None`). A held file map is gone: `document` is `None` and reads raise `Gone`.

A zero-byte file is not an empty document and not a reason to retry. There is no valid library file of length zero: the library never writes one, and an empty map is written as the two bytes `{}`. A zero-byte path means a broken write or a truncation. The first read raises `EmptyFileError`, a subclass of `DocumentError`, and does not try again. The error propagates. It is not `{}`, not `Gone`, and not `DocumentError` from the retry path. The path exists, so the directory key stays a member.

Tests, not implemented:

- `tests/test_filemap.py::test_missing_file_is_gone_and_empty_object_is_empty_document` — bytes `{}` load as `{}` with `gone` false. After the path is removed, `document` is `None`, reads raise `Gone`, and the directory key raises `KeyError`.
- `tests/test_filemap.py::test_zero_byte_file_raises_immediately` — a zero-length file raises `EmptyFileError` on the first read, with no retry. The error is a `DocumentError` and is not `Gone`. The document is not `{}`. The directory key is still a member.
- `tests/test_filemap.py::test_empty_map_is_written_as_empty_object` — clearing a document or writing `{}` stores `{}`, not a zero-length file.

### 10. `pop` on a directory key returns a dict, and `pop` of a field writes

`DirMap.pop(key)` deletes that file and its lock sidecar (rule 14), drops `key` from the map, and returns a plain dict copy of the document. The copy is not a `FileMap`. Editing it does not write. A `FileMap` already held for `key` then follows rule 2: `document` is `None` and reads raise `Gone`. A missing key raises `KeyError`. `pop(key, default)` returns `default` and does not change the disk.

`FileMap.pop(field)` is an ordinary mapping pop on a live document. It removes `field`, writes the remaining document with the atomic rename from rule 8, and returns the value that was stored. A missing field raises `KeyError` unless a default is passed. If the path is already gone, `pop` raises `Gone` and does not create the file.

Tests, not implemented:

- `tests/test_dirmap.py::test_pop_returns_a_dict_copy_and_drops_the_key` — `pop("a")` returns `{"label": "alpha", "count": 3}` as a `dict`, the file is gone, `"a"` is not a member, and a held file map for `"a"` has `document is None`.
- `tests/test_filemap.py::test_pop_field_writes_the_document_and_returns_the_value` — `pop("count")` returns `3`, the file is the atomic-rename result without `count`, and `pop` on a gone map raises `Gone` without creating the path.

### 11. Legacy cache objects follow the gone rule

Per-file objects from the legacy constructors follow rules 2 and 3 for both `use_cache=True` and `use_cache=False`. A missing file makes reads raise `Gone` and `document` return `None`. Item assignment does not recreate the file. `dump()` does not recreate it either. Recreate goes through `create` on the underlying file map, or through a directory-map assignment when the caller has one.

`from_id` on an id whose file is absent raises `FileNotFoundError` when it has to open the path. It does not construct an empty document. With `use_cache=True`, a later `from_id` for an object already cached returns that object, which is gone.

Test, not implemented: `tests/test_compat.py::test_legacy_object_goes_gone_for_both_cache_settings`.

### 12. Locks coordinate library users; outside edits are detected

The guarantee is advisory `flock` on the sibling lock file, and the directory lock taken by `DirMap.batch`. A library writer waits for another library writer that holds the lock. The lock file is not the document.

The lock does not stop a shell `rm`, `mv`, or overwrite. Those edits are detected, not prevented:

- A library write still lands by the atomic rename in rule 8, so a crash does not leave a half-written document.
- A `batch` that loaded a file an outsider then changed or removed raises `Conflict` and leaves that outsider's disk state, rule 7.
- A removed path is gone, rule 2. A replacement at the same path is loaded, rule 5. A rename to another key drops the old key, rule 4.
- A library delete also removes the sidecar, rule 14. An outside `rm` does not.

Test, not implemented: `tests/test_concurrency.py::test_library_writers_exclude_each_other_and_rm_does_not_take_the_lock` — one library writer blocks another on the same file, and a shell `rm` during that lock returns without waiting. The removal is then visible as `Gone` or as a `Conflict` on commit, not as a blocked `rm`.

### 13. An optional callback when a key disappears

`DirMap(..., on_remove=None)`. `on_remove` is a callable `(key, last_document_or_None)` or `None`. `None` is the default and is a no-op: the map does not call anything and does not copy documents for a callback. No polling thread and no extra watcher are added for it. The only work is during a disk check the caller already made, or during `del` / `pop`.

It runs once per removal, when this map first notices that a key it had observed is gone:

- an external `rm` or a rename away, noticed by the next `in`, lookup, iteration, or `len`
- `del records[key]` and `DirMap.pop(key)` in this process

It does not run for a same-path replacement. The key is still there. A key this map never observed does not produce a call. Removing the same key again, after it was recreated, is a new removal and runs the callback once more.

`key` is the string key. `last_document_or_None` is a plain dict copy of the last document this map loaded for that key, or `None` if it never loaded one. It is not a `FileMap`. Editing the dict does not write. The map does not open a deleted file just to fill this argument.

The key is already absent when the callback runs, including when the callback was `del` or `pop` and the file is already deleted. An exception from `on_remove` propagates to the caller. The map does not put the key back and does not call `on_remove` for further keys in that same check.

Test, not implemented:

- `tests/test_dirmap.py::test_on_remove_fires_once_per_disappeared_key` — with no callback, an external `rm` does no extra work and raises nothing from a callback. With `on_remove`, an external `rm` noticed by iteration calls it once with `("a", {"label": "alpha"})` if that document had been loaded, and with `("a", None)` if only the name had been seen. `del` and `pop` each call it once. A second check does not call it again. A same-path overwrite does not call it. A raised exception propagates, and the key stays absent.

### 14. A library delete removes the document and then its lock sidecar

`del records[key]`, `DirMap.pop(key)`, a directory-batch commit that deletes a key, and `FileMap.remove()` delete the document through the library. The lock sidecar is `.{filename}.lock` beside the document (`lock_path_for`). The library removes it. Callers do not.

The protocol, for cooperating processes:

1. Take the exclusive sidecar lock, the same `FcntlLock` writers use. If this process already holds that lock object, the take is reentrant. A different file description in this process is not reentrant: `flock` on a second descriptor blocks, so deletion reuses the document's lock object.
2. After `flock` returns, keep the lock only if the open file description still refers to the directory entry (`fstat` inode and device match `stat` of the path). If the entry was unlinked or replaced, close the descriptor and take the lock again. Every acquire does this, including writers, so a waiter blocked on an unlinked sidecar does not treat that stale inode as exclusion against a new sidecar.
3. While the lock is held, unlink the document and fsync the directory. A missing document is not an error.
4. Unlink the sidecar while the lock is still held, and only if the path still names the inode we hold. Then fsync the directory. Releasing the lock closes the descriptor. The lock was on an inode that no longer has a name.
5. Do not unlink the sidecar a second time. A writer that arrives after step 4 creates a new sidecar (a new inode) and may create the document. This delete does not remove that new pair.

When a directory index exists, it is updated in this hold before step 4. The stamp is cleared first, the document is unlinked, the index is published without that key, and only then is the sidecar unlinked. Rule 16.

Unlinking the sidecar after the lock was released would let a writer lock the old sidecar and recreate the document, and the following unlink would remove the sidecar from under them. A third process could then create another sidecar and also acquire it. Both would write. Step 4 closes that race.

An outside `rm` of the document does not take the lock and does not remove the sidecar. The key is still an implicit delete (rule 1). The sidecar stays until `prune_orphan_locks` or a later library delete of that path.

A library move of a document onto another path holds the source sidecar across the move and drops it the same way, once the source path is no longer a regular file.

Tests:

- `tests/test_lock_lifecycle.py::test_delete_removes_the_document_and_the_sidecar`
- `tests/test_lock_lifecycle.py::test_pop_batch_and_rollback_sidecar`
- `tests/test_lock_lifecycle.py::test_filemap_remove_deletes_the_sidecar`
- `tests/test_lock_lifecycle.py::test_external_rm_leaves_the_sidecar`
- `tests/test_lock_lifecycle.py::test_delete_waits_while_another_process_holds_the_lock`
- `tests/test_lock_lifecycle.py::test_waiter_locks_a_new_sidecar_after_unlink`
- `tests/test_lock_lifecycle.py::test_writer_and_deleter_leave_no_orphan_sidecar`
- `tests/test_lock_lifecycle.py::test_remove_reenters_a_lock_this_thread_already_holds`

### 15. Orphan sidecars can be pruned while other processes run

`prune_orphan_locks(directory, suffix=".json")` and `DirMap.prune_orphan_locks()` remove sidecar files whose document is not a regular file. A sidecar is `.{document_name}.lock` where `document_name` ends with the suffix. The directory lock `.order_trees.lock` is not one of those, and it is left in place. Names that are not regular files are skipped.

For each candidate, if the document is a regular file, the sidecar stays. Otherwise the pruner tries a non-blocking exclusive lock:

- If that fails, someone holds the sidecar (or this process holds it on another descriptor) and the sidecar stays, even though the document is gone.
- If the lock is acquired, the document is checked again. When it is still absent and the descriptor still names the directory entry, the sidecar is unlinked while the lock is held, then the lock is released.
- If the document is a regular file once the lock is held, the sidecar stays.

Pruning does not delete documents. It does not wait on a lock another process holds. It does not delete a directory index, the index stamp, or the index lock. Those names are not document sidecars. Rule 16.

Tests:

- `tests/test_lock_lifecycle.py::test_prune_removes_free_orphans_and_skips_held_locks`
- `tests/test_lock_lifecycle.py::test_prune_respects_a_custom_suffix`
- `tests/test_lock_lifecycle.py::test_prune_missing_directory_and_rejects_a_file`

### 16. An optional directory index is derived data

The documents are the source of truth. An index beside them stores each document's parsed object and its file signature so a full load can skip opening every file. The index is optional. Nothing creates one until `rebuild_index` (or `DirMap.rebuild_index`). Deleting the index file turns maintenance off. The next rebuild of the same files writes the same bytes.

The index file is `.order_trees.index`. The stamp is `.order_trees.index.gen`. The index lock is `.order_trees.index.lock`. All three are dotfiles, so a directory scan does not treat them as documents. The stamp is a generation. The generation is the SHA-256 of the canonical index entries. Readers trust the index only when all of these hold:

- the index parses, its version is 1, and its suffix is the suffix being read
- the generation stored in the index is the hash of its entries
- the stamp text equals that generation
- the set of document names in the directory equals the indexed names
- each document's `(mtime_ns, ctime_ns, size, inode)` equals the indexed signature

Any miss is stale. `read_documents` and `DirMap.documents` then read every document and return those objects. They do not create files, do not take the index lock, and do not rewrite a stale index. A read-only directory can still be read. `verify_index` does the same checks and then parses every document and compares the objects. It does not write. `content` means the signatures agreed and the objects did not.

Writers that change a document keep a live index in step with that change. The document sidecar is acquired first (rules 14 and 15, and the same order `DirMap.batch` already uses for the directory lock). The index lock is next, and only when an index, a stamp, or an index lock is already present. The stamp is cleared before the document is mutated and written again only after the new index bytes are durable. Clearing the stamp covers a signature that does not move. Publishing the index after the document covers a crash in between: the stamp does not match, so a reader scans. The published entries for the other keys are the ones already in the index; the changed key is the document just written, or is removed when the file is gone.

That hold covers `FileMap` item writes, `update`, `pop` of a field, `replace`, `create`, nested writes, `DirMap` assignment, `del`, `DirMap.pop`, a batch commit's writes and deletes, `FileMap.remove`, `delete_document`, and `transfer_document`. A batch that rolls back does not touch the index. A failed document write restores the stamp it cleared. A failure to publish after the document is durable leaves the stamp cleared and the document write stands. Two writers serialize on the index lock, so one publish cannot drop the other's key. The index lock is not the directory lock and it is not a document sidecar. `prune_orphan_locks` leaves the index, the stamp, and the index lock in place.

`transfer_document` clears the stamps, moves the file, then removes the source key and adds the destination key while the source sidecar is still held. A destination whose bytes are not a document is left stale rather than indexed as something else. A directory with no index does not gain one from the move.

`python -m order_trees.index rebuild DIRECTORY` rebuilds. `python -m order_trees.index verify DIRECTORY` checks and does not write. Verify exits 0 when the index is fresh and 1 when it is not.

Tests:

- `tests/test_index.py::test_rebuild_is_deterministic_and_round_trips`
- `tests/test_index.py::test_documents_use_the_index_and_fall_back_when_it_is_gone`
- `tests/test_index.py::test_writers_keep_the_index_fresh`
- `tests/test_index.py::test_crash_before_publish_is_stale_and_not_wrong`
- `tests/test_index.py::test_failed_write_restores_a_fresh_index`
- `tests/test_index.py::test_reads_do_not_write`
- `tests/test_index.py::test_transfer_updates_both_directories`
- `tests/test_index.py::test_prune_leaves_the_index_and_a_stale_index_is_not_trusted`
- `tests/test_index.py::test_concurrent_writers_leave_a_fresh_index`
- `tests/test_index.py::test_cli_rebuild_and_verify`
