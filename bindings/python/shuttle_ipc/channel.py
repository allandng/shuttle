"""The ``Channel`` handle and its two borrow guards.

One ``Channel`` wraps one ``shuttle_channel*``. Roles are bound lazily by the C
layer — a handle becomes the producer on its first write/acquire_write and the
consumer on its first read/acquire_read — so this class exposes both sides and
leaves the binding where the ABI puts it.

Blocking control mirrors the ABI: blocking is the default, ``nonblock=True``
sets ``SHUTTLE_NONBLOCK`` (try-semantics). ``timeout=`` is a convenience layered
on top, not an ABI feature — see ``_attempt``.
"""
from __future__ import annotations

import functools
import os
import time
from typing import (TYPE_CHECKING, Any, Callable, NamedTuple, Optional,
                    Tuple, Union)

from . import _ffi
from .errors import (DROPPED, ERR_WOULD_BLOCK, InvalidArgs, ShuttleError,
                     WouldBlock, check, error_for_code)

if TYPE_CHECKING:
    from types import TracebackType
    from typing import Type

    from typing_extensions import Buffer

    # What every `library=` argument accepts: a loaded Library, a path, or
    # None for the default search.
    LibraryArg = Union[_ffi.Library, str, "os.PathLike[str]", None]
    PathArg = Union[str, bytes, "os.PathLike[str]", "os.PathLike[bytes]"]

__all__ = ["Channel", "BorrowedMessage", "Reservation", "Stats", "unlink",
           "unlink_file"]


class Stats(NamedTuple):
    """Snapshot of a segment's counters (``shuttle_get_stats``, v1.2).

    Byte counts are PAYLOAD bytes: the 8-byte frame header — and, on a channel
    created with ``CREATE_ALIGNED_SPANS``, the page padding — are transport
    overhead and are excluded, so these are directly comparable to the lengths
    you passed in. Each field is individually exact and monotonic; the five are
    not sampled atomically, so a snapshot taken while traffic flows may show
    ``msgs_read`` trailing ``msgs_written``.
    """

    msgs_written: int
    bytes_written: int
    msgs_dropped: int
    msgs_read: int
    bytes_read: int


# Polling schedule for the emulated `timeout=` (see _attempt): start tight,
# back off to a millisecond so a long timeout does not burn a core.
_POLL_MIN = 50e-6
_POLL_MAX = 1e-3


class _Guard:
    """Shared machinery for the two borrow guards.

    Python cannot enforce a borrow lifetime the way Rust's ``Borrowed<'a>``
    does. What it can do is refuse to serve a stale view: on release the
    memoryview is invalidated and every later access raises.

    That covers the view itself. Anything the caller derived from it — a slice,
    ``np.frombuffer(view)`` — is a separate object that cannot be revoked. Such
    an object keeps the mapping alive (see ``Channel._span``), so using it late
    reads whatever the ring holds by then, but never unmapped memory.
    """

    __slots__ = ("_channel", "_handle", "_base", "_view", "_len", "_released",
                 "_address")

    _stale_message = "borrow used after release"

    def __init__(self, channel: Channel, handle: Any, view: memoryview,
                 base: memoryview, length: int, address: int = 0) -> None:
        self._channel = channel
        self._handle = handle
        self._base = base
        self._view = view
        self._len = length
        self._address = address
        self._released = False

    @property
    def view(self) -> memoryview:
        if self._released:
            raise ShuttleError(self._stale_message)
        return self._view

    @property
    def address(self) -> int:
        """The span's address in this process, as an integer.

        The reason it is exposed: the APIs a zero-copy handoff targets take a
        raw pointer, not a buffer object — ``cudaHostRegister``, Metal's
        ``newBufferWithBytesNoCopy``, an ``mmap``-style ioctl. Several of them
        also require it to be page-aligned, which is what
        ``CREATE_ALIGNED_SPANS`` guarantees:

            assert borrow.address % mmap.PAGESIZE == 0

        Valid only until release, exactly like ``view``.
        """
        if self._released:
            raise ShuttleError(self._stale_message)
        return self._address

    def __len__(self) -> int:
        return self._len

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        raise NotImplementedError

    def _invalidate(self) -> None:
        """Drop our references to segment memory. Never raises.

        ``memoryview.release()`` raises ``BufferError`` if the caller exported
        the view (``np.frombuffer(view)`` and friends). We still mark the guard
        released — the C-side release has already happened by then — and the
        exported object is documented as aliasing memory the peer may reuse.
        """
        self._released = True
        self._handle = None  # a dead guard must not hold the mapping open
        for mv in (self._view, self._base):
            try:
                mv.release()
            except BufferError:
                pass

    def __enter__(self) -> memoryview:
        return self.view

    def __exit__(self, exc_type: Optional[Type[BaseException]],
                 exc: Optional[BaseException],
                 tb: Optional[TracebackType]) -> None:
        self.release()


class BorrowedMessage(_Guard):
    """A zero-copy view of one message, borrowed in place from the segment.

    Yielded by ``Channel.acquire_read``. The bytes live in shared memory and
    stay valid only until ``release`` — after that the producer may overwrite
    them, so the view is invalidated rather than left pointing at reusable
    memory. The view is read-only: a consumer has no business writing into the
    ring.

        with channel.acquire_read() as payload:   # memoryview, no copy
            total = sum(payload)                  # indexed in place
    """

    __slots__ = ()

    _stale_message = "borrowed payload used after release_read"

    def release(self) -> None:
        """Return the bytes to the producer (``shuttle_release_read``).

        Idempotent. The C release runs first, then the view is invalidated —
        the same order as the reference binding in tests/ffi/py_consumer.py.
        """
        if self._released:
            return
        channel = self._channel
        rc = channel._lib.shuttle_release_read(self._handle)
        self._invalidate()
        channel._borrow = None
        check(rc, "release_read")

    def tobytes(self) -> bytes:
        """An owned copy of the payload. Defeats zero-copy — be deliberate."""
        return bytes(self.view)


class Reservation(_Guard):
    """A writable span reserved in the segment, not yet published.

    Yielded by ``Channel.acquire_write``. Fill ``view``, then ``commit(n)`` to
    publish the first ``n`` bytes (``n`` defaults to the full reservation).
    Nothing is visible to the consumer until the commit.

    The C ABI has no cancel: a reservation ends only at ``shuttle_commit_write``
    (docs/API.md). This wrapper does not invent one — a reservation dropped
    without a commit publishes nothing and stays outstanding, and the next
    ``write`` or ``acquire_write`` on that channel fails with ``InvalidArgs``.
    Used as a context manager, ``Reservation`` therefore commits the full span
    on a clean exit; on an exception it leaves the span uncommitted, because
    publishing half-written bytes would be worse than a stuck handle. To carry
    on after that, call ``channel.commit_write(0)``: the consumer sees one
    empty message, and the producer is usable again.
    """

    __slots__ = ()

    _stale_message = "write reservation used after commit_write"

    def commit(self, actual_len: Optional[int] = None) -> None:
        """Publish ``actual_len`` bytes (``<=`` the reserved length)."""
        if self._released:
            raise ShuttleError(self._stale_message)
        if actual_len is None:
            actual_len = self._len
        if actual_len > self._len:
            raise ValueError(
                "commit of {} bytes exceeds the {}-byte reservation".format(
                    actual_len, self._len
                )
            )
        channel = self._channel
        rc = channel._lib.shuttle_commit_write(self._handle, actual_len)
        self._invalidate()
        channel._reservation = None
        check(rc, "commit_write")

    def __exit__(self, exc_type: Optional[Type[BaseException]],
                 exc: Optional[BaseException],
                 tb: Optional[TracebackType]) -> None:
        if exc_type is None and not self._released:
            self.commit()


class Channel:
    """A handle on one Shuttle channel.

    Construct with ``Channel.create`` or ``Channel.open`` — the constructor is
    not part of the public API. Usable as a context manager; ``close`` is
    idempotent and never fails.
    """

    __slots__ = (
        "_library",
        "_ffi",
        "_lib",
        "_handle",
        "_name",
        "_max_payload",
        "_borrow",
        "_reservation",
        "__weakref__",
    )

    def __init__(self, library: _ffi.Library, handle: Any, name: PathArg,
                 max_payload: Optional[int] = None) -> None:
        self._library = library
        self._ffi = library.ffi
        self._lib = library.lib
        # Owned: shuttle_close runs when the last reference to this cdata goes,
        # not when close() is called. Besides this attribute, references are
        # held by every call in progress and every live span (see _span), so
        # neither another thread's close() nor a leftover NumPy array can end up
        # on unmapped memory. The partial holds the library too: it must not be
        # dlclosed before the handle is.
        self._handle = library.ffi.gc(
            handle, functools.partial(_close_handle, library))
        self._name = name
        self._max_payload = max_payload
        self._borrow: Optional[BorrowedMessage] = None
        self._reservation: Optional[Reservation] = None

    # --- lifecycle -----------------------------------------------------

    @classmethod
    def create(cls, name: Union[str, bytes], capacity: int, max_payload: int,
               huge_pages: bool = False, flags: int = 0,
               library: LibraryArg = None) -> Channel:
        """Create a new channel and return a handle on it.

        ``name`` must start with ``/`` (max 30 chars on macOS, 254 on Linux)
        and must not already exist. ``capacity`` must be at least
        ``max_payload + 8`` — the 8 bytes are the frame header, and the rule is
        what makes a permanently-unsatisfiable write impossible. (With
        ``CREATE_ALIGNED_SPANS`` the floor rises to
        ``page + round_up(max_payload, page)``, because that is what one frame
        costs there; too small is ``CapacityTooSmall`` either way.)

        ``huge_pages=True`` sets ``SHUTTLE_CREATE_HUGEPAGES`` and routes through
        ``shuttle_create_ex`` (v1.1). It is advisory: it takes effect only where
        the kernel THP policy permits, and is a no-op elsewhere.

        ``flags`` carries any other create-time bits, OR'd together::

            from shuttle_ipc import CREATE_STATS, CREATE_ALIGNED_SPANS
            Channel.create(name, cap, maxp,
                           flags=CREATE_STATS | CREATE_ALIGNED_SPANS)

        Two of them decide **which peers can attach**, so choose deliberately:
        ``CREATE_STATS`` bumps the segment layout version (pre-v1.2 openers get
        ``BadVersion``) and ``CREATE_ALIGNED_SPANS`` page-rounds the segment's
        geometry (pre-v1.4 openers get ``Corrupt``). Unknown bits are masked off
        by the C layer and never persisted, so passing a flag an older library
        does not implement is not an error — it simply does nothing.
        """
        lib_ = _resolve_library(library)
        ffi = lib_.ffi
        errp = ffi.new("int*")
        cname = _encode(name)
        if huge_pages:
            flags |= _ffi.CREATE_HUGEPAGES
        if flags:
            handle = lib_.lib.shuttle_create_ex(cname, capacity, max_payload,
                                                flags, errp)
        else:
            # Plain shuttle_create, not create_ex(..., 0, ...): identical in
            # behavior, but it keeps the frozen v1 entry point on the default
            # path, where the binding's own coverage is thickest.
            handle = lib_.lib.shuttle_create(cname, capacity, max_payload,
                                             errp)
        if handle == ffi.NULL:
            raise error_for_code(errp[0], "create {!r}".format(name))
        return cls(lib_, handle, name, max_payload)

    @classmethod
    def create_file(cls, path: PathArg, capacity: int, max_payload: int,
                    flags: int = 0, library: LibraryArg = None) -> Channel:
        """Create a channel whose segment is a FILE at ``path`` (v1.4).

        The bytes live in an ordinary file instead of a POSIX shm object, so
        ``capacity`` is bounded by the filesystem rather than by RAM (or by
        ``/dev/shm``) and the OS page cache decides which pages are resident.
        Everything else about the channel is identical — same framing, same
        header, same crash story (see docs/API.md, "File-backed channels").

        ``path`` must be **absolute**; a relative or empty path raises
        ``InvalidArgs``, because a channel's identity must not depend on which
        directory each peer was started in. There is no shm-style name-length
        limit here, only the filesystem's own (which arrives as ``NameTooLong``).

        ``flags`` takes the same bits as ``create`` with one exception: the
        hugetlb bits raise ``InvalidArgs``, since a hugetlbfs backing and a
        caller-chosen path name two different segments. ``CREATE_FILE_BACKED``
        is set for you.

        An existing file raises ``Exists`` and is left untouched — that refusal
        is the recovery point for a stale file left by a previous boot: unlink
        it deliberately, then create again.

        Durability is an explicit **non-goal**: the library never calls
        ``msync``, and the file is a transport medium, not a database.
        """
        lib_ = _resolve_library(library)
        ffi = lib_.ffi
        errp = ffi.new("int*")
        handle = lib_.lib.shuttle_create_file(_encode_path(path), capacity,
                                              max_payload, flags, errp)
        if handle == ffi.NULL:
            raise error_for_code(errp[0], "create_file {!r}".format(path))
        return cls(lib_, handle, path, max_payload)

    @classmethod
    def open_file(cls, path: PathArg, library: LibraryArg = None) -> Channel:
        """Attach to the file-backed channel in the file at ``path`` (v1.4).

        The same bounded init wait and the same header validation ``open``
        performs. That matters more here than for shm: a file survives a reboot,
        so it can be a stale segment (or not a segment at all), and those checks
        are what turn that into ``Corrupt`` / ``InitTimeout`` instead of
        garbage.
        """
        lib_ = _resolve_library(library)
        ffi = lib_.ffi
        errp = ffi.new("int*")
        handle = lib_.lib.shuttle_open_file(_encode_path(path), errp)
        if handle == ffi.NULL:
            raise error_for_code(errp[0], "open_file {!r}".format(path))
        return cls(lib_, handle, path)

    @staticmethod
    def unlink_file(path: PathArg, library: LibraryArg = None) -> None:
        """Remove a file-backed segment's file. Live mappings stay valid."""
        lib_ = _resolve_library(library)
        check(lib_.lib.shuttle_unlink_file(_encode_path(path)),
              "unlink_file {!r}".format(path))

    @classmethod
    def open(cls, name: Union[str, bytes],
             library: LibraryArg = None) -> Channel:
        """Attach to an existing channel.

        Waits (bounded, 5 s) for the creator's readiness publication, then
        validates the header before trusting any field. ``max_payload`` is not
        knowable through this path — the ABI exposes no getter — so the copy
        read sizes its buffer adaptively.
        """
        lib_ = _resolve_library(library)
        ffi = lib_.ffi
        errp = ffi.new("int*")
        handle = lib_.lib.shuttle_open(_encode(name), errp)
        if handle == ffi.NULL:
            raise error_for_code(errp[0], "open {!r}".format(name))
        return cls(lib_, handle, name)

    @staticmethod
    def unlink(name: Union[str, bytes], library: LibraryArg = None) -> None:
        """Remove the named shm object. Live mappings stay valid until closed."""
        lib_ = _resolve_library(library)
        check(lib_.lib.shuttle_unlink(_encode(name)),
              "unlink {!r}".format(name))

    def close(self) -> None:
        """Unmap and free the handle. The named object survives — see unlink.

        Idempotent, and never fails. Any outstanding borrow or reservation is
        invalidated.

        The memory is unmapped at once unless something is still using it: a
        slice or NumPy array taken from a view, or a call blocked in another
        thread. In that case it is unmapped when the last such user is gone.
        ``close`` does not wake a blocked call.
        """
        handle, self._handle = self._handle, None
        if handle is None:
            return
        for guard in (self._borrow, self._reservation):
            if guard is not None and not guard.released:
                guard._invalidate()
        self._borrow = None
        self._reservation = None

    @property
    def name(self) -> PathArg:
        return self._name

    @property
    def max_payload(self) -> Optional[int]:
        """The channel's max payload, or ``None`` on an opened handle."""
        return self._max_payload

    @property
    def closed(self) -> bool:
        return self._handle is None

    def keepalive(self) -> None:
        """Bump this side's heartbeat without moving data.

        Sparse-traffic peers must call this, or the other side eventually
        declares them dead and a blocking wait aborts with ``PeerDead``.

        A handle has a side only once it has been used. Before its first read
        or write, this call bumps both sides, which can hide a dead peer. A
        consumer can take its side without consuming anything by calling
        ``peek_next``.
        """
        self._lib.shuttle_keepalive(self._require_handle())

    # --- producer side -------------------------------------------------

    def write(self, data: Buffer, nonblock: bool = False,
              timeout: Optional[float] = None,
              drop_newest: bool = False) -> bool:
        """Copy path: frame and enqueue ``data`` as one message.

        Blocking by default (the C layer spins briefly, then parks).
        ``nonblock=True`` raises ``WouldBlock`` instead of parking.
        ``timeout=`` gives up after that many seconds, raising ``WouldBlock``.

        ``drop_newest=True`` (v1.3) opts into the LOSSY policy for this one
        call: it never parks, and a message that does not fit right now is
        thrown away rather than reported as an error. Returns ``True`` if the
        message was written and ``False`` if it was dropped — so a caller has to
        look, which is the point. Nothing already queued is disturbed by a drop,
        and the drop is counted in ``msgs_dropped`` on a ``CREATE_STATS``
        segment. An oversized payload is still ``TooBig``: a message that could
        never fit in any ring state is a bug, not backpressure.

        Without ``drop_newest`` the return is always ``True`` — the call either
        succeeded or raised.
        """
        handle = self._require_handle()
        self._reject_outstanding(self._reservation, "write reservation")
        if drop_newest and (nonblock or timeout is not None):
            raise ValueError(
                "drop_newest already implies try-semantics; do not combine "
                "it with nonblock= or timeout=")
        # from_buffer keeps this zero-copy on the way in and gets the byte
        # length right for any buffer (a memoryview's len() counts items). The
        # `with` drops our export of `data` on the way out even when we raise;
        # otherwise the traceback would keep it, and a caller handling
        # WouldBlock could not resize its own bytearray.
        with self._ffi.from_buffer(data) as src:
            length = len(src)
            buf = src if length else self._ffi.NULL
            if drop_newest:
                rc = check(
                    self._lib.shuttle_write(handle, buf, length,
                                            _ffi.DROP_NEWEST), "write")
                return rc != DROPPED
            self._attempt(
                lambda flags: self._lib.shuttle_write(handle, buf, length,
                                                      flags),
                nonblock, timeout, "write")
            return True

    def acquire_write(self, length: int, nonblock: bool = False,
                      timeout: Optional[float] = None) -> Reservation:
        """Zero-copy path: reserve ``length`` contiguous writable bytes.

        Returns a ``Reservation`` whose ``view`` is a writable memoryview over
        the segment. Nothing is published until ``commit``. At most one
        reservation may be outstanding per handle.
        """
        handle = self._require_handle()
        self._reject_outstanding(self._reservation, "write reservation")
        ptrp = self._ffi.new("void**")
        self._attempt(
            lambda flags: self._lib.shuttle_acquire_write(
                handle, ptrp, length, flags),
            nonblock, timeout, "acquire_write")
        base = self._span(handle, ptrp[0], length)
        res = Reservation(self, handle, base, base, length,
                          self._address_of(ptrp[0]))
        self._reservation = res
        return res

    def commit_write(self, actual_len: int) -> None:
        """Publish ``actual_len`` bytes of the outstanding reservation.

        The ABI-mirroring form; ``Reservation.commit`` is the same call with the
        guard invalidation attached, and is what you normally want.
        """
        rc = self._lib.shuttle_commit_write(self._require_handle(), actual_len)
        res = self._reservation
        if rc == 0 and res is not None and not res.released:
            res._invalidate()
            self._reservation = None
        check(rc, "commit_write")

    # --- consumer side -------------------------------------------------

    def read(self, max_len: Optional[int] = None, nonblock: bool = False,
             timeout: Optional[float] = None) -> bytes:
        """Copy path: dequeue the next message and return it as ``bytes``.

        ``max_len`` bounds the destination buffer: a longer message raises
        ``TooBig`` and stays queued. Leave it ``None`` to take a message of any
        size. Raises ``InvalidArgs`` while a borrow from ``acquire_read`` is
        outstanding, because the next message is then the borrowed one.
        """
        handle = self._require_handle()
        self._reject_outstanding(self._borrow, "read borrow")
        ffi = self._ffi
        if max_len is None:
            # Borrow, copy out, release: one copy into a buffer of exactly the
            # right size, whatever the message length. If the copy is cut short
            # (MemoryError, Ctrl-C) the message is still queued.
            ptr, length = self._acquire(handle, nonblock, timeout, "read")
            data = bytes(ffi.buffer(ptr, length)) if length else b""
            check(self._lib.shuttle_release_read(handle), "read")
            return data
        out = ffi.new("char[]", max_len) if max_len else ffi.NULL
        n = self._attempt(
            lambda flags: self._lib.shuttle_read(handle, out, max_len, flags),
            nonblock, timeout, "read")
        return bytes(ffi.buffer(out, n)) if n else b""

    def acquire_read(self, nonblock: bool = False,
                     timeout: Optional[float] = None) -> BorrowedMessage:
        """Zero-copy path: borrow the next message in place.

        Returns a ``BorrowedMessage`` context manager yielding a read-only
        memoryview over the segment — no copy is taken anywhere on this path.
        The view is invalidated on release; touching it afterward raises. A
        slice of the view, or an array built on it, is not: finish with those
        before the release, or copy.
        """
        handle = self._require_handle()
        self._reject_outstanding(self._borrow, "read borrow")
        ptr, length = self._acquire(handle, nonblock, timeout, "acquire_read")
        base = self._span(handle, ptr, length)
        # The address comes from the pointer the ABI returned, not from the
        # memoryview: an empty message has no buffer to take an address from,
        # and its span is still a real (page-aligned, under
        # CREATE_ALIGNED_SPANS) location in the segment.
        msg = BorrowedMessage(self, handle, base.toreadonly(), base, length,
                              self._address_of(ptr))
        self._borrow = msg
        return msg

    def peek_next(self) -> Optional[int]:
        """Length of the next **un-borrowed** message, or ``None`` (v1.4).

        Answers "has the next message arrived, and how big is it?" without
        acquiring it. Returns the payload length as an ``int``, or ``None`` when
        nothing beyond the current borrow is committed yet — ``None`` is the
        ordinary "not here yet", not an error, which is why this returns it
        instead of raising ``WouldBlock``.

        Never blocks, never copies, never moves a cursor, and never creates or
        disturbs a borrow. Its whole reason for existing is that borrows are
        strictly release-before-acquire: while you hold message N,
        ``acquire_read`` hands you N again, so this is the only way to see N+1
        before letting go of N::

            with channel.acquire_read() as payload:
                nxt = channel.peek_next()      # None, or N+1's length
                if nxt is not None:
                    buf = bytearray(nxt)       # size the next step now

        A length answer stays true (the producer never un-publishes); a ``None``
        may be stale the instant you get it — it can only under-report. Raises
        ``Corrupt`` if the frame header holds a length the producer could never
        have written, the same verdict the acquire path reaches.
        """
        lenp = self._ffi.new("size_t*")
        rc = self._lib.shuttle_peek_next(self._require_handle(), lenp)
        if rc == ERR_WOULD_BLOCK:
            return None
        check(rc, "peek_next")
        return int(lenp[0])

    def release_read(self) -> None:
        """Release the outstanding borrow (the ABI-mirroring form)."""
        msg = self._borrow
        if msg is not None and not msg.released:
            msg.release()
            return
        check(self._lib.shuttle_release_read(self._require_handle()),
              "release_read")

    # --- statistics ----------------------------------------------------

    def get_stats(self) -> Stats:
        """Copy out the segment's counters as a ``Stats`` tuple.

        Either side may call it, and so may any third process that merely
        opened the segment — the counters live in the segment, not the handle.
        Raises ``NoStats`` if the channel was not created with ``CREATE_STATS``
        (on such a segment those bytes are payload, and nothing reads them).
        """
        out = self._ffi.new("shuttle_stats*")
        check(self._lib.shuttle_get_stats(self._require_handle(), out),
              "get_stats")
        return Stats(out.msgs_written, out.bytes_written, out.msgs_dropped,
                     out.msgs_read, out.bytes_read)

    # --- internals -----------------------------------------------------

    def _acquire(self, handle: Any, nonblock: bool,
                 timeout: Optional[float], context: str) -> Tuple[Any, int]:
        """``shuttle_acquire_read`` as a ``(pointer, length)`` pair."""
        ptrp = self._ffi.new("const void**")
        lenp = self._ffi.new("size_t*")
        self._attempt(
            lambda flags: self._lib.shuttle_acquire_read(
                handle, ptrp, lenp, flags),
            nonblock, timeout, context)
        return ptrp[0], lenp[0]

    def _span(self, handle: Any, ptr: Any, length: int) -> memoryview:
        """A memoryview over segment bytes that keeps the mapping alive.

        Releasing a memoryview does not reach the slices and arrays derived
        from it, and those would dangle once the segment is unmapped. They all
        keep the underlying ``ffi.buffer`` alive, though, and it keeps its
        pointer alive, so hanging a reference to ``handle`` on the pointer is
        enough to postpone the unmap until the last of them is gone.
        """
        if not length:
            return memoryview(bytearray())
        pinned = self._ffi.gc(ptr, functools.partial(_unpin, handle))
        return memoryview(self._ffi.buffer(pinned, length))

    def _address_of(self, ptr: Any) -> int:
        """The integer address of a cdata pointer into the segment."""
        return int(self._ffi.cast("uintptr_t", ptr))

    def _require_handle(self) -> Any:
        if self._handle is None:
            raise ShuttleError("channel {!r} is closed".format(self._name))
        return self._handle

    @staticmethod
    def _reject_outstanding(guard: Optional[_Guard], what: str) -> None:
        """Enforce "at most one borrow/reservation per handle" (docs/API.md).

        The C layer enforces this itself on the write side; on the read side a
        repeat acquire is idempotent there, which would silently orphan the
        first guard and its view. The binding holds the documented contract on
        both sides so the guards stay in step with the segment.
        """
        if guard is not None and not guard.released:
            raise InvalidArgs(
                "a {} is already outstanding on this channel".format(what))

    def _attempt(self, op: Callable[[int], int], nonblock: bool,
                 timeout: Optional[float], context: str) -> int:
        """Run ``op(flags)`` under the requested blocking policy.

        The ABI has exactly two modes: park, or fail with ``WOULD_BLOCK``.
        There is no deadline variant, so a ``timeout`` is emulated by repeating
        the non-blocking call with a backing-off sleep. That is polling, not
        parking — pass ``timeout=None`` on any hot path and let the C layer
        park instead.
        """
        if nonblock and timeout is not None:
            raise ValueError("pass nonblock=True or timeout=, not both")
        if nonblock:
            return check(op(_ffi.NONBLOCK), context)
        if timeout is None:
            return check(op(0), context)
        if timeout <= 0:
            return check(op(_ffi.NONBLOCK), context)
        deadline = time.monotonic() + timeout
        delay = _POLL_MIN
        while True:
            rc = op(_ffi.NONBLOCK)
            if rc != ERR_WOULD_BLOCK:
                return check(rc, context)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WouldBlock(context=context)
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, _POLL_MAX)

    # --- sugar ---------------------------------------------------------

    def __enter__(self) -> Channel:
        return self

    def __exit__(self, exc_type: Optional[Type[BaseException]],
                 exc: Optional[BaseException],
                 tb: Optional[TracebackType]) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def __repr__(self) -> str:
        state = "closed" if self.closed else "open"
        return "<shuttle_ipc.Channel {!r} {}>".format(self._name, state)


def unlink(name: Union[str, bytes], library: LibraryArg = None) -> None:
    """Module-level alias for ``Channel.unlink``."""
    Channel.unlink(name, library=library)


def unlink_file(path: PathArg, library: LibraryArg = None) -> None:
    """Module-level alias for ``Channel.unlink_file`` (v1.4)."""
    Channel.unlink_file(path, library=library)


def _close_handle(library: _ffi.Library, handle: Any) -> None:
    library.lib.shuttle_close(handle)


def _unpin(handle: Any, ptr: Any) -> None:
    """Nothing to do: dropping the reference to ``handle`` was the point."""


def _encode(name: Union[str, bytes]) -> bytes:
    """An shm name as the bytes the C layer receives."""
    return _reject_nul(name if isinstance(name, bytes)
                       else name.encode("utf-8"))


def _encode_path(path: PathArg) -> bytes:
    """A file path (``str``, ``bytes`` or ``os.PathLike``), likewise."""
    return _reject_nul(os.fsencode(path))


def _reject_nul(raw: bytes) -> bytes:
    if b"\0" in raw:
        # C would stop reading at the NUL and act on a different, shorter name.
        raise InvalidArgs("name contains a NUL byte: {!r}".format(raw))
    return raw


def _resolve_library(library: LibraryArg) -> _ffi.Library:
    """Accept an already-loaded ``Library``, a path, or ``None`` (the default)."""
    if isinstance(library, _ffi.Library):
        return library
    return _ffi.load_library(library)
