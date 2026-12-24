"""Shared memory behind ``CACHE_DRIVER=mmap`` (standard library only).

Every worker of the same machine maps one file (``/dev/shm`` on Linux, the temp
folder elsewhere). It holds:

- an index of fixed 16-slot sets. Counters live inside their slot, so ``incr``
  only takes a lock on one set;
- a log of 1 MB segments with the values. When it is full the oldest segment is
  reused, but live server-side sessions found in it are moved, not dropped;
- one version number per model table, so ``delete("model:users:*")`` is O(1)
  and reaches every worker.

Rules that keep it safe:

- Reads take no lock. Slots and values carry a CRC32, so a half-written entry
  is retried under the lock and never returned.
- Locks are OS byte-range locks: the kernel frees them if a worker is killed.
  Waits are bounded, and the caller falls back to per-process memory.
- Space is reserved with real writes before it is mapped: a full ``/dev/shm``
  is an ``OSError`` here instead of a SIGBUS that kills the worker.
- Values are JSON, text or bytes (no pickle). A value JSON cannot reproduce
  exactly (``datetime``, ``Decimal``, tuples...) stays in the memory of each
  worker, with its original type, and only its invalidation is shared.

Use it through ``lila.core.cache.Cache``.
"""

from __future__ import annotations

import atexit
import errno
import hashlib
import marshal
import mmap
import os
import re
import stat
import struct
import tempfile
import threading
import time
import zlib
from collections import OrderedDict
from fnmatch import fnmatchcase
from typing import Any, List, Optional, Tuple

from lila.core.responses import orjson_dumps, orjson_loads

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
    import msvcrt

_LAYOUT = 1
_MAGIC = b"LILAMM%02d" % _LAYOUT
_INF = float("inf")

# File layout: header | table versions | segment table | set sequence | index | segments
_HEADER = struct.Struct("<8sIIII")  # magic, sets, segments, usable segments, current segment
_USABLE_AT, _CURRENT_AT, _CAPPED_AT, _MOVED_AT, _SALT_AT = 16, 20, 24, 25, 32
_U32, _U64 = struct.Struct("<I"), struct.Struct("<Q")
_TABLES = 4096
_SEGMENT = struct.Struct("<QQ")  # generation, used bytes
SEGMENT_SIZE = 1024 * 1024

_WAYS = 16
_HASH = 16
_KEY_BYTES = 64
_SLOT = struct.Struct("<BBHIdQqQI")  # kind, session, key length, value length, expiry, version, value, generation, table version
_SLOT_SIZE = 4 + _SLOT.size + _KEY_BYTES
_HASHES_SIZE = _WAYS * _HASH
_SET_SIZE = _HASHES_SIZE + _WAYS * _SLOT_SIZE
_ZERO = bytes(_HASH)

_RECORD = struct.Struct("<16sIBBII")  # key hash, crc, tag, session, key length, value length

_COUNTER, _VALUE, _LOCAL = 1, 2, 3
_TEXT, _BYTES, _JSON = 1, 2, 3

# Lock bytes sit far beyond the data: they are only names for the kernel.
_LOCK_BASE = 1 << 30
_LOCK_INIT = _LOCK_BASE
_LOCK_ALLOC = _LOCK_BASE + 1
_LOCK_TABLES = _LOCK_BASE + 2
_LOCK_PRESENCE = _LOCK_BASE + 16
_MAX_PROCESSES = 1024
_LOCK_SETS = _LOCK_PRESENCE + _MAX_PROCESSES
_BUSY = {errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK, getattr(errno, "EDEADLK", errno.EACCES)}

LOCK_TIMEOUT = 0.5
_CHECK_EVERY = 2.0

_TABLE_PATTERN = re.compile(r"model:[^:*?\[]+:\*")


class SharedCacheError(RuntimeError):
    """The shared memory cannot be used right now (callers fall back)."""


if fcntl is not None:
    def _lock(fd: int, offset: int, length: int = 1) -> None:
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, length, offset)

    def _unlock(fd: int, offset: int, length: int = 1) -> None:
        fcntl.lockf(fd, fcntl.LOCK_UN, length, offset)
else:
    def _lock(fd: int, offset: int, length: int = 1) -> None:
        os.lseek(fd, offset, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, length)

    def _unlock(fd: int, offset: int, length: int = 1) -> None:
        os.lseek(fd, offset, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, length)


def _wait_lock(fd: int, offset: int, timeout: float = LOCK_TIMEOUT) -> None:
    try:
        _lock(fd, offset)
        return
    except OSError as exc:
        if exc.errno not in _BUSY:
            raise
    deadline = time.monotonic() + timeout
    tries = 0
    while True:
        tries += 1
        # Holders need a few microseconds: yield first, sleep only if it lasts.
        time.sleep(0 if tries < 50 else min(0.002, 0.00005 * (tries - 49)))
        try:
            _lock(fd, offset)
            return
        except OSError as exc:
            if exc.errno not in _BUSY:
                raise
        if time.monotonic() > deadline:
            raise SharedCacheError("timed out waiting for another worker")


def _pwrite(fd: int, data: bytes, offset: int) -> None:
    view = memoryview(data)
    while view:
        if hasattr(os, "pwrite"):
            written = os.pwrite(fd, view, offset)
        else:
            os.lseek(fd, offset, os.SEEK_SET)
            written = os.write(fd, view)
        view = view[written:]
        offset += written


def _reserve(fd: int, start: int, end: int) -> None:
    """Allocates real pages; a full disk or tmpfs raises ``OSError`` (ENOSPC)."""
    chunk = bytes(1024 * 1024)
    while start < end:
        size = min(len(chunk), end - start)
        _pwrite(fd, chunk[:size], start)
        start += size


def encode(value: Any) -> Optional[Tuple[int, bytes]]:
    """``(tag, raw)`` or None when the value would come back changed."""
    kind = type(value)
    try:
        if kind is str:
            return _TEXT, value.encode("utf-8")
        if kind is bytes:
            return _BYTES, value
        raw = orjson_dumps(value)
        # Same marshal bytes = same types all the way down. marshal is only
        # written here to compare; it is never stored nor loaded.
        if marshal.dumps(orjson_loads(raw), 2) == marshal.dumps(value, 2):
            return _JSON, raw
    except Exception:
        pass
    return None


def decode(tag: int, raw: bytes) -> Any:
    if tag == _TEXT:
        return raw.decode("utf-8")
    return raw if tag == _BYTES else orjson_loads(raw)


def default_path(project: str, sets: int, segments: int) -> str:
    """One file per user, project and size: every worker computes the same name."""
    user = os.getuid() if hasattr(os, "getuid") else 0
    digest = hashlib.sha256(f"{os.path.realpath(project)}|{_LAYOUT}|{sets}|{segments}".encode()).hexdigest()[:20]
    folder = "/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK) else tempfile.gettempdir()
    return os.path.join(folder, f"lila-{user}-{digest}.cache")


def _hash_index(hashes: bytes, needle: bytes) -> int:
    """Slot number of ``needle`` in the 16 hashes of a set, or -1."""
    at = hashes.find(needle)
    while at >= 0:
        if at % _HASH == 0:
            return at // _HASH
        at = hashes.find(needle, at + 1)
    return -1


_instances: "dict[str, SharedCache]" = {}
_instances_lock = threading.Lock()


class SharedCache:
    """Cache and counters shared by the processes that open the same ``path``."""

    def __init__(self, path: str, sets: int, segments: int, local_bytes: int, local_items: int):
        self.path = path
        self._sets = sets
        self._segments = segments
        self._tables_at = 4096
        self._segments_at = self._tables_at + _TABLES * 8
        self._sequence_at = self._segments_at + segments * _SEGMENT.size
        index_at = self._sequence_at + sets * 8
        self._index_at = index_at + (-index_at % 4096)
        self._data_at = self._index_at + sets * _SET_SIZE
        self._size = self._data_at + segments * SEGMENT_SIZE
        # In-process copies: decoded values, valid only while the slot keeps their version.
        self._local: "OrderedDict[str, tuple]" = OrderedDict()
        self._local_bytes = 0
        self._local_max_bytes = local_bytes
        self._local_max_items = local_items
        self._table_ids: dict = {}
        self._mutex = threading.Lock()
        self._check_at = 0.0
        self._fd = -1
        self._map: Any = None
        self._presence = -1
        self._salt = b""
        self._attach()

    # ------------------------------------------------------------------
    # Open / close
    # ------------------------------------------------------------------
    @classmethod
    def open(
        cls, project: str, *, max_mb: float = 64, max_items: int = 10000, path: Optional[str] = None
    ) -> "SharedCache":
        """Opens (or joins) the shared memory of ``project``.

        ``max_mb`` is split: 3/4 for the shared values, 1/4 for the decoded
        copies each worker keeps. The index adds about 4 MB.
        """
        segments = min(512, max(2, int(max_mb * 0.75)))
        sets = 256
        while sets * _WAYS < max_items * 3 and sets < 65536:
            sets *= 2
        path = os.path.abspath(path) if path else default_path(project, sets, segments)
        with _instances_lock:
            # Never two descriptors per process: closing one drops the locks of the other.
            found = _instances.get(path)
            if found is not None and found._map is not None:
                return found
            instance = cls(path, sets, segments, max(65536, int(max_mb * 1024 * 1024 / 4)), max_items)
            _instances[path] = instance
            return instance

    def _open_file(self) -> int:
        flags = os.O_RDWR | os.O_CREAT
        for name in ("O_CLOEXEC", "O_NOFOLLOW", "O_BINARY", "O_NOINHERIT"):
            flags |= getattr(os, name, 0)
        fd = os.open(self.path, flags, 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (
            hasattr(os, "getuid") and (info.st_uid != os.geteuid() or info.st_mode & 0o077)
        ):
            os.close(fd)
            raise SharedCacheError(f"{self.path} belongs to another user or is readable by others")
        return fd

    def _same_file(self, fd: int) -> bool:
        if fcntl is None:  # Windows does not delete open files
            return True
        try:
            mine, current = os.fstat(fd), os.stat(self.path)
        except OSError:
            return False
        return (mine.st_ino, mine.st_dev) == (current.st_ino, current.st_dev)

    def _is_alone(self, fd: int) -> bool:
        """True when no live process uses the file (caller holds the init lock)."""
        try:
            _lock(fd, _LOCK_PRESENCE, _MAX_PROCESSES)
        except OSError as exc:
            if exc.errno not in _BUSY:
                raise
            return False
        _unlock(fd, _LOCK_PRESENCE, _MAX_PROCESSES)
        return True

    def _announce(self, fd: int) -> int:
        """Holds one byte for the life of the process: "I am using this file"."""
        for step in range(_MAX_PROCESSES):
            byte = _LOCK_PRESENCE + (os.getpid() + step) % _MAX_PROCESSES
            try:
                _lock(fd, byte)
                return byte
            except OSError as exc:
                if exc.errno not in _BUSY:
                    raise
        raise SharedCacheError("too many processes share the cache")

    def _attach(self, source: Any = None) -> None:
        """Maps the file. The first process formats it (or copies ``source``)."""
        for _ in range(20):
            try:
                fd = self._open_file()
            except PermissionError:
                if fcntl is not None:
                    raise
                time.sleep(0.05)  # Windows: the last worker is still deleting it
                continue
            try:
                _wait_lock(fd, _LOCK_INIT, 10.0)
                if not self._same_file(fd):  # the last worker removed it meanwhile
                    os.close(fd)
                    continue
                if self._is_alone(fd):
                    try:
                        self._format(fd, source)
                    except OSError:
                        os.ftruncate(fd, 0)
                        if fcntl is not None:
                            os.unlink(self.path)
                        raise
                mapped = mmap.mmap(fd, self._size)
                header = _HEADER.unpack_from(mapped, 0)
                if header[:3] != (_MAGIC, self._sets, self._segments):
                    raise SharedCacheError(f"{self.path} has another layout")
                self._presence = self._announce(fd)
                _unlock(fd, _LOCK_INIT)
            except BaseException:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
            self._fd, self._map = fd, mapped
            self._salt = mapped[_SALT_AT:_SALT_AT + 16]
            self._forget_all()
            return
        raise SharedCacheError(f"could not open {self.path}")

    def _format(self, fd: int, source: Any) -> None:
        os.ftruncate(fd, 0)
        os.ftruncate(fd, self._size)
        usable = _U32.unpack_from(source, _USABLE_AT)[0] if source is not None else 1
        end = self._data_at + usable * SEGMENT_SIZE
        _reserve(fd, 0, end)
        current = capped = 0
        salt = os.urandom(16)  # nobody outside can pick keys that share a set
        if source is not None:
            current = _U32.unpack_from(source, _CURRENT_AT)[0]
            capped = source[_CAPPED_AT]
            salt = source[_SALT_AT:_SALT_AT + 16]
            for start in range(4096, end, SEGMENT_SIZE):
                _pwrite(fd, source[start:min(end, start + SEGMENT_SIZE)], start)
        header = _HEADER.pack(_MAGIC, self._sets, self._segments, usable, current)
        header = (header + bytes([capped, 0])).ljust(_SALT_AT, b"\0") + salt
        _pwrite(fd, header, 0)  # last: an interrupted format has no magic

    def _relocate(self) -> None:
        """The file was deleted while in use (``rm``, or systemd-logind cleaning
        ``/dev/shm`` when the service user closes an SSH session). The memory is
        still mapped, so the first worker that notices writes it back."""
        with self._mutex:
            fd, mapped = self._fd, self._map
            if mapped is None or self._same_file(fd):
                return
            _wait_lock(fd, _LOCK_INIT, 10.0)
            try:
                mapped[_MOVED_AT] = 1  # the other workers follow on their next call
                self._fd, self._map = -1, None
                self._attach(source=mapped)
            finally:
                os.close(fd)

    def close(self) -> None:
        """Leaves the shared memory; the last process also deletes the file."""
        with _instances_lock:
            if _instances.get(self.path) is self:
                del _instances[self.path]
        with self._mutex:
            fd, mapped, self._fd, self._map = self._fd, self._map, -1, None
            if mapped is None:
                return
            last = False
            try:
                _wait_lock(fd, _LOCK_INIT, 1.0)
                _unlock(fd, self._presence)
                last = self._is_alone(fd)
                if last and fcntl is not None and self._same_file(fd):
                    os.unlink(self.path)
            except (OSError, SharedCacheError):
                pass
            mapped.close()
            os.close(fd)
            if last and fcntl is None:
                try:
                    os.unlink(self.path)
                except OSError:
                    pass
            self._forget_all()

    @property
    def closed(self) -> bool:
        return self._map is None

    def _after_fork(self) -> None:
        self._mutex = threading.Lock()
        if self._map is not None:
            try:
                self._presence = self._announce(self._fd)
            except (OSError, SharedCacheError):
                pass

    # ------------------------------------------------------------------
    # Slots (index)
    # ------------------------------------------------------------------
    def _begin(self, key: str) -> Tuple[Any, bytes, bytes, int, float]:
        now = time.time()
        mapped = self._map
        if mapped is None:
            raise SharedCacheError("closed")
        if mapped[_MOVED_AT] or not 0 <= self._check_at - now <= _CHECK_EVERY:
            self._check_at = now + _CHECK_EVERY
            if not self._same_file(self._fd):
                self._relocate()
            mapped = self._map
        raw_key = key.encode("utf-8", "surrogatepass")
        digest = hashlib.blake2b(raw_key, digest_size=_HASH, salt=self._salt).digest()
        return mapped, raw_key, digest, int.from_bytes(digest[:4], "little") % self._sets, now

    def _slot(self, mapped: Any, number: int, digest: bytes) -> Tuple[int, Optional[tuple]]:
        """``(way, slot)``. ``way`` is -1 when missing; ``slot`` is None when damaged."""
        base = self._index_at + number * _SET_SIZE
        way = _hash_index(mapped[base:base + _HASHES_SIZE], digest)
        if way < 0:
            return -1, None
        at = base + _HASHES_SIZE + way * _SLOT_SIZE
        raw = mapped[at:at + _SLOT_SIZE]
        # Seeded with the hash: a slot reused by another key never matches.
        if zlib.crc32(raw[4:], int.from_bytes(digest[4:8], "little")) != _U32.unpack_from(raw)[0]:
            return way, None
        return way, _SLOT.unpack_from(raw, 4)

    def _write_slot(self, mapped: Any, number: int, way: int, digest: bytes, raw_key: bytes, slot: tuple) -> None:
        base = self._index_at + number * _SET_SIZE
        body = _SLOT.pack(*slot) + raw_key[:_KEY_BYTES].ljust(_KEY_BYTES, b"\0")
        at = base + _HASHES_SIZE + way * _SLOT_SIZE
        mapped[at:at + _SLOT_SIZE] = _U32.pack(zlib.crc32(body, int.from_bytes(digest[4:8], "little"))) + body
        at = base + way * _HASH
        if mapped[at:at + _HASH] != digest:
            mapped[at:at + _HASH] = digest

    def _wipe(self, mapped: Any, number: int, way: int) -> None:
        at = self._index_at + number * _SET_SIZE + way * _HASH
        mapped[at:at + _HASH] = _ZERO

    def _free_way(self, mapped: Any, number: int, now: float) -> int:
        """An empty slot, else the least valuable: dead, values, counters, sessions."""
        base = self._index_at + number * _SET_SIZE
        way = _hash_index(mapped[base:base + _HASHES_SIZE], _ZERO)
        if way >= 0:
            return way
        ranked = []
        for way in range(_WAYS):
            slot = _SLOT.unpack_from(mapped, base + _HASHES_SIZE + way * _SLOT_SIZE + 4)
            kind, session, expiry = slot[0], slot[1], slot[4]
            rank = 0 if expiry <= now else 3 if session else 2 if kind == _COUNTER else 1
            ranked.append((rank, expiry, way))
        return min(ranked)[2]

    def _next_version(self, mapped: Any, number: int) -> int:
        at = self._sequence_at + number * 8
        version = _U64.unpack_from(mapped, at)[0] + 1
        _U64.pack_into(mapped, at, version)
        return version

    def _table_at(self, key: str) -> int:
        """Offset of the version of ``model:<table>``, or 0 for any other key."""
        if not key.startswith("model:"):
            return 0
        end = key.find(":", 6)
        if end < 0:
            return 0
        name = key[:end]
        found = self._table_ids.get(name)
        if found is None:
            if len(self._table_ids) > 10000:
                self._table_ids.clear()
            number = int.from_bytes(hashlib.blake2b(name.encode("utf-8", "surrogatepass"), digest_size=4).digest(), "little")
            found = self._table_ids[name] = self._tables_at + number % _TABLES * 8
        return found

    def _table_version(self, mapped: Any, key: str) -> int:
        at = self._table_at(key)
        return _U32.unpack_from(mapped, at)[0] if at else 0

    # ------------------------------------------------------------------
    # Values (segments)
    # ------------------------------------------------------------------
    def _record(self, mapped: Any, digest: bytes, slot: tuple) -> Optional[Tuple[int, bytes, bytes]]:
        """``(tag, key, raw)``, or None when the segment was reused or is damaged."""
        length, at, generation = slot[3], slot[6], slot[7]
        segment = (at - self._data_at) // SEGMENT_SIZE
        if not 0 <= segment < self._segments:
            return None
        if _SEGMENT.unpack_from(mapped, self._segments_at + segment * _SEGMENT.size)[0] != generation:
            return None
        found, crc, tag, _, key_length, value_length = _RECORD.unpack_from(mapped, at)
        end = at + _RECORD.size + key_length + value_length
        if found != digest or value_length != length or end > self._size:
            return None
        payload = mapped[at + _RECORD.size:end]
        if zlib.crc32(payload) != crc:
            return None
        return tag, payload[:key_length], payload[key_length:]

    def _append(self, mapped: Any, digest: bytes, raw_key: bytes, tag: int, raw: bytes, session: bool, now: float):
        """Writes a value at the end of the log: ``(offset, generation)`` or None."""
        payload = raw_key + raw
        size = _RECORD.size + len(payload)
        if size > SEGMENT_SIZE:
            return None
        record = _RECORD.pack(digest, zlib.crc32(payload), tag, session, len(raw_key), len(raw)) + payload
        with self._mutex:
            _wait_lock(self._fd, _LOCK_ALLOC)
            try:
                segment = self._make_room(mapped, size, now)
                table_at = self._segments_at + segment * _SEGMENT.size
                generation, used = _SEGMENT.unpack_from(mapped, table_at)
                at = self._data_at + segment * SEGMENT_SIZE + used
                mapped[at:at + size] = record
                # After the data: a worker killed here leaves no broken record.
                _SEGMENT.pack_into(mapped, table_at, generation, used + size)
                return at, generation
            finally:
                _unlock(self._fd, _LOCK_ALLOC)

    def _make_room(self, mapped: Any, size: int, now: float) -> int:
        """Segment with ``size`` free bytes (caller holds the alloc lock)."""
        current = _U32.unpack_from(mapped, _CURRENT_AT)[0]
        if _SEGMENT.unpack_from(mapped, self._segments_at + current * _SEGMENT.size)[1] + size <= SEGMENT_SIZE:
            return current
        usable = _U32.unpack_from(mapped, _USABLE_AT)[0]
        if usable < self._segments and not mapped[_CAPPED_AT] and current == usable - 1:
            start = self._data_at + usable * SEGMENT_SIZE
            try:
                _reserve(self._fd, start, start + SEGMENT_SIZE)
            except OSError:
                mapped[_CAPPED_AT] = 1  # no space left: keep reusing what we have
            else:
                _U32.pack_into(mapped, _USABLE_AT, usable + 1)
                _U32.pack_into(mapped, _CURRENT_AT, usable)
                return usable
        for _ in range(max(8, usable // 4)):
            current = (current + 1) % usable
            used = self._recycle(mapped, current, now)
            if used is not None and used + size <= SEGMENT_SIZE:
                return current
        # Practically everything is live sessions: only now the oldest ones go.
        current = (current + 1) % usable
        self._recycle(mapped, current, now, drop_sessions=True)
        return current

    def _recycle(self, mapped: Any, segment: int, now: float, drop_sessions: bool = False) -> Optional[int]:
        """Empties a segment, keeping its live sessions. Returns the used bytes,
        or None when it was left alone because it is mostly live sessions."""
        table_at = self._segments_at + segment * _SEGMENT.size
        start = self._data_at + segment * SEGMENT_SIZE
        generation, used = _SEGMENT.unpack_from(mapped, table_at)
        keep: List[tuple] = []
        if not drop_sessions:
            data = mapped[start:start + used]
            at = 0
            while at + _RECORD.size <= used:
                digest, _, _, session, key_length, value_length = _RECORD.unpack_from(data, at)
                end = at + _RECORD.size + key_length + value_length
                if end > used:
                    break
                if session:
                    number = int.from_bytes(digest[:4], "little") % self._sets
                    slot = self._slot(mapped, number, digest)[1]
                    if slot and slot[0] == _VALUE and slot[4] > now and (slot[6], slot[7]) == (start + at, generation):
                        keep.append((digest, number, start + at, data[at:end]))
                at = end
            if sum(len(item[3]) for item in keep) > SEGMENT_SIZE * 3 // 4:
                return None
        _SEGMENT.pack_into(mapped, table_at, generation + 1, 0)
        _U32.pack_into(mapped, _CURRENT_AT, segment)
        used = 0
        for digest, number, old_at, record in keep:
            _wait_lock(self._fd, _LOCK_SETS + number)
            try:
                way, slot = self._slot(mapped, number, digest)
                if slot is None or (slot[0], slot[6], slot[7]) != (_VALUE, old_at, generation):
                    continue
                mapped[start + used:start + used + len(record)] = record
                key_length = _RECORD.unpack_from(record)[4]
                moved = slot[:6] + (start + used, generation + 1, slot[8])
                used += len(record)
                _SEGMENT.pack_into(mapped, table_at, generation + 1, used)
                self._write_slot(mapped, number, way, digest, record[_RECORD.size:_RECORD.size + key_length], moved)
            finally:
                _unlock(self._fd, _LOCK_SETS + number)
        return used

    # ------------------------------------------------------------------
    # Copies kept by this process
    # ------------------------------------------------------------------
    def _remember(self, key: str, value: Any, expiry: float, version: int, size: int) -> None:
        with self._mutex:
            self._forget(key)
            size += len(key) + 200
            if size > self._local_max_bytes:
                return
            self._local[key] = (value, expiry, version, size)
            self._local_bytes += size
            while self._local_bytes > self._local_max_bytes or len(self._local) > self._local_max_items:
                self._local_bytes -= self._local.popitem(last=False)[1][3]

    def _forget(self, key: str) -> None:
        entry = self._local.pop(key, None)
        if entry is not None:
            self._local_bytes -= entry[3]

    def _forget_all(self) -> None:
        self._local.clear()
        self._local_bytes = 0

    # ------------------------------------------------------------------
    # Operations
    # ------------------------------------------------------------------
    def get(self, key: str) -> Any:
        mapped, _, digest, number, now = self._begin(key)
        for _ in range(3):
            way, slot = self._slot(mapped, number, digest)
            if way < 0:
                return None
            if slot is None:  # being written right now
                continue
            if slot[4] <= now or slot[8] != self._table_version(mapped, key):
                return None
            if slot[0] == _COUNTER:
                return slot[6]
            local = self._local.get(key)
            if local is not None and local[2] == slot[5] and local[1] > now:
                try:
                    self._local.move_to_end(key)
                except KeyError:  # evicted by another thread
                    pass
                return local[0]
            if slot[0] == _LOCAL:
                return None
            record = self._record(mapped, digest, slot)
            if record is not None:
                return self._keep(key, record, slot)
        return self._get_locked(key, digest, number, now)

    def _keep(self, key: str, record: tuple, slot: tuple) -> Any:
        value = decode(record[0], record[2])
        self._remember(key, value, slot[4], slot[5], len(record[2]) * (3 if record[0] == _JSON else 1))
        return value

    def _get_locked(self, key: str, digest: bytes, number: int, now: float) -> Any:
        """Last word on an entry that looked damaged or whose segment was reused."""
        with self._mutex:
            mapped = self._map
            _wait_lock(self._fd, _LOCK_ALLOC)
            try:
                _wait_lock(self._fd, _LOCK_SETS + number)
                try:
                    way, slot = self._slot(mapped, number, digest)
                    if way < 0:
                        return None
                    record = self._record(mapped, digest, slot) if slot and slot[0] == _VALUE else None
                    if slot is None or (slot[0] == _VALUE and record is None):
                        self._wipe(mapped, number, way)
                        return None
                    alive = slot[4] > now and slot[8] == self._table_version(mapped, key)
                finally:
                    _unlock(self._fd, _LOCK_SETS + number)
            finally:
                _unlock(self._fd, _LOCK_ALLOC)
        if not alive or slot[0] == _LOCAL:
            return None
        return slot[6] if slot[0] == _COUNTER else self._keep(key, record, slot)

    def set(self, key: str, value: Any, ttl: float) -> None:
        mapped, raw_key, digest, number, now = self._begin(key)
        expiry = now + ttl if ttl > 0 else _INF
        session = key.startswith("session:")
        kind, content, length, generation, size = _LOCAL, 0, 0, 0, 0
        if type(value) is int and -(1 << 63) <= value < 1 << 63:
            kind, content = _COUNTER, value
        else:
            encoded = encode(value)
            if encoded is not None:
                place = self._append(mapped, digest, raw_key, encoded[0], encoded[1], session, now)
                length = len(encoded[1])
                size = length * (3 if encoded[0] == _JSON else 1)
                if place is not None:
                    kind = _VALUE
                    content, generation = place
            if kind == _LOCAL and not size:
                size = _guess_size(value)
        with self._mutex:
            _wait_lock(self._fd, _LOCK_SETS + number)
            try:
                table = self._table_version(mapped, key)
                way, slot = self._slot(mapped, number, digest)
                if way < 0:
                    way = self._free_way(mapped, number, now)
                version = 0
                shared_expiry = expiry
                if kind == _LOCAL and slot and slot[0] == _LOCAL and slot[4] > now and slot[8] == table:
                    mine = self._local.get(key)
                    if mine is None or mine[2] != slot[5] or mine[1] <= now:
                        # Another worker holds its own copy and we just filled ours:
                        # join its version. Replacing a live copy starts a new one.
                        version, shared_expiry = slot[5], max(slot[4], expiry)
                version = version or self._next_version(mapped, number)
                self._write_slot(mapped, number, way, digest, raw_key, (
                    kind, session, min(len(raw_key), 65535), length if kind == _VALUE else 0,
                    shared_expiry, version, content, generation, table,
                ))
            finally:
                _unlock(self._fd, _LOCK_SETS + number)
        if kind != _COUNTER:
            self._remember(key, value, expiry, version, size)

    def incr(self, key: str, ttl: float) -> int:
        mapped, raw_key, digest, number, now = self._begin(key)
        with self._mutex:
            _wait_lock(self._fd, _LOCK_SETS + number)
            try:
                way, slot = self._slot(mapped, number, digest)
                table = self._table_version(mapped, key)
                count, expiry, version = 0, now + ttl if ttl > 0 else _INF, 0
                if slot and slot[4] > now and slot[8] == table:
                    expiry = slot[4]
                    if slot[0] == _COUNTER:
                        count, version = slot[6], slot[5]
                    elif slot[0] == _VALUE:
                        record = self._record(mapped, digest, slot)
                        try:
                            count = int(decode(record[0], record[2])) if record else 0
                        except (TypeError, ValueError):
                            count = 0
                if way < 0:
                    way = self._free_way(mapped, number, now)
                count += 1
                version = version or self._next_version(mapped, number)
                self._write_slot(mapped, number, way, digest, raw_key, (
                    _COUNTER, key.startswith("session:"), min(len(raw_key), 65535), 0, expiry, version, count, 0, table,
                ))
                return count
            finally:
                _unlock(self._fd, _LOCK_SETS + number)

    def delete(self, key: str) -> None:
        mapped, _, digest, number, _ = self._begin(key)
        with self._mutex:
            self._forget(key)
            _wait_lock(self._fd, _LOCK_SETS + number)
            try:
                way = self._slot(mapped, number, digest)[0]
                if way >= 0:
                    self._wipe(mapped, number, way)
            finally:
                _unlock(self._fd, _LOCK_SETS + number)

    @staticmethod
    def is_table_pattern(pattern: str) -> bool:
        """``model:<table>:*`` is one version bump instead of a scan."""
        return _TABLE_PATTERN.fullmatch(pattern) is not None

    def delete_pattern(self, pattern: str) -> None:
        mapped = self._begin(pattern)[0]
        if self.is_table_pattern(pattern):
            at = self._table_at(pattern)
            with self._mutex:
                _wait_lock(self._fd, _LOCK_TABLES)
                try:
                    _U32.pack_into(mapped, at, (_U32.unpack_from(mapped, at)[0] + 1) & 0xFFFFFFFF)
                finally:
                    _unlock(self._fd, _LOCK_TABLES)
            return
        literal = re.split(r"[*?\[]", pattern, maxsplit=1)[0].encode("utf-8", "surrogatepass")[:_KEY_BYTES]

        def matches(digest: bytes, slot: tuple, inline: bytes) -> bool:
            if slot[2] > _KEY_BYTES:
                record = self._record(mapped, digest, slot) if slot[0] == _VALUE else None
                if record is None:  # only the start of the key is known
                    return inline.startswith(literal)
                return fnmatchcase(record[1].decode("utf-8", "surrogatepass"), pattern)
            return fnmatchcase(inline[:slot[2]].decode("utf-8", "surrogatepass"), pattern)

        self._sweep(mapped, matches)
        with self._mutex:
            for key in [key for key in self._local if fnmatchcase(key, pattern)]:
                self._forget(key)

    def clear(self, include_sessions: bool = False) -> None:
        mapped = self._begin("")[0]
        self._sweep(mapped, lambda digest, slot, inline: include_sessions or not slot[1])
        with self._mutex:
            for key in [key for key in self._local if include_sessions or not key.startswith("session:")]:
                self._forget(key)

    def _sweep(self, mapped: Any, matches: Any) -> None:
        empty = bytes(_HASHES_SIZE)
        for number in range(self._sets):
            base = self._index_at + number * _SET_SIZE
            if mapped[base:base + _HASHES_SIZE] == empty:
                continue
            with self._mutex:
                _wait_lock(self._fd, _LOCK_SETS + number)
                try:
                    hashes = mapped[base:base + _HASHES_SIZE]
                    for way in range(_WAYS):
                        digest = hashes[way * _HASH:(way + 1) * _HASH]
                        if digest == _ZERO:
                            continue
                        slot = self._slot(mapped, number, digest)[1]
                        at = base + _HASHES_SIZE + (way + 1) * _SLOT_SIZE - _KEY_BYTES
                        if slot is None or matches(digest, slot, mapped[at:at + _KEY_BYTES]):
                            self._wipe(mapped, number, way)
                finally:
                    _unlock(self._fd, _LOCK_SETS + number)

    def stats(self) -> dict:
        mapped = self._map
        if mapped is None:
            return {}
        items = 0
        empty = bytes(_HASHES_SIZE)
        for number in range(self._sets):
            base = self._index_at + number * _SET_SIZE
            hashes = mapped[base:base + _HASHES_SIZE]
            if hashes == empty:
                continue
            items += _WAYS - sum(1 for way in range(_WAYS) if hashes[way * _HASH:(way + 1) * _HASH] == _ZERO)
        usable = _U32.unpack_from(mapped, _USABLE_AT)[0]
        used = sum(
            _SEGMENT.unpack_from(mapped, self._segments_at + number * _SEGMENT.size)[1] for number in range(usable)
        )
        return {
            "items": items,
            "bytes": used,
            "max_bytes": self._segments * SEGMENT_SIZE,
            "local_items": len(self._local),
            "local_bytes": self._local_bytes,
        }


def _guess_size(value: Any) -> int:
    try:
        return len(orjson_dumps(value)) * 3
    except Exception:
        return 512


def _close_all() -> None:
    for instance in list(_instances.values()):
        try:
            instance.close()
        except Exception:
            pass


def _after_fork_in_child() -> None:
    global _instances_lock
    _instances_lock = threading.Lock()
    for instance in list(_instances.values()):
        instance._after_fork()


atexit.register(_close_all)
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)
