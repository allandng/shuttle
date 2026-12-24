# Shuttle C ABI reference

This page documents the frozen `extern "C"` surface in
[`include/shuttle/shuttle_c.h`](../include/shuttle/shuttle_c.h). The header is
plain C and is the source of truth for bindings. No exception crosses the
boundary. Every failure is an integer code.

`SHUTTLE_ABI_VERSION` is `1`. The surface is at v1.4 (see
[ABI versions](#abi-versions)).

**Contents**

- [Function table](#function-table)
- [Conventions](#conventions): return values, blocking, roles and threads
- [Sizing a channel](#sizing-a-channel)
- [Functions](#functions): one entry each
- [Error codes](#error-codes)
- [Channel lifecycle](#channel-lifecycle)
- [Zero-copy borrow rules](#zero-copy-borrow-rules)
- [Backpressure](#backpressure): drop-newest, drain-to-latest
- [Liveness](#liveness): when `PEER_DEAD` is reported
- [File-backed channels](#file-backed-channels-v14)
- [Statistics](#statistics)
- [Segment layout](#segment-layout)
- [ABI versions](#abi-versions)
- [Platform differences](#platform-differences)
- [Language bindings](#language-bindings)

In this page, short names such as `WOULD_BLOCK` stand for the full constant,
`SHUTTLE_ERR_WOULD_BLOCK`.

---

## Function table

| Function | What it does | Since |
|---|---|---|
| [`shuttle_create`](#shuttle_create) | Create a channel in shared memory | v1 |
| [`shuttle_create_ex`](#shuttle_create_ex) | The same, with create flags | v1.1 |
| [`shuttle_open`](#shuttle_open) | Attach to an existing channel by name | v1 |
| [`shuttle_close`](#shuttle_close) | Unmap and free the local handle | v1 |
| [`shuttle_unlink`](#shuttle_unlink) | Remove the name | v1 |
| [`shuttle_create_file`](#shuttle_create_file--shuttle_open_file--shuttle_unlink_file) | Create a channel in a file | v1.4 |
| [`shuttle_open_file`](#shuttle_create_file--shuttle_open_file--shuttle_unlink_file) | Attach to a channel in a file | v1.4 |
| [`shuttle_unlink_file`](#shuttle_create_file--shuttle_open_file--shuttle_unlink_file) | Remove the file | v1.4 |
| [`shuttle_write`](#shuttle_write) | Copy one message in | v1 |
| [`shuttle_read`](#shuttle_read) | Copy one message out | v1 |
| [`shuttle_acquire_write`](#shuttle_acquire_write) | Reserve space in the segment | v1 |
| [`shuttle_commit_write`](#shuttle_commit_write) | Publish the reservation | v1 |
| [`shuttle_acquire_read`](#shuttle_acquire_read) | Borrow the next message in place | v1 |
| [`shuttle_release_read`](#shuttle_release_read) | Return the borrow | v1 |
| [`shuttle_peek_next`](#shuttle_peek_next) | Length of the next message, without taking it | v1.4 |
| [`shuttle_keepalive`](#shuttle_keepalive) | Bump the heartbeat without moving data | v1 |
| [`shuttle_get_stats`](#shuttle_get_stats) | Read the segment's counters | v1.2 |

Flags come in two separate sets. Do not mix them.

| Per-op flag (`int flags`) | Value | Accepted by |
|---|---|---|
| `SHUTTLE_NONBLOCK` | `0x1` | write, read, acquire_write, acquire_read |
| `SHUTTLE_DROP_NEWEST` | `0x2` | write only |

| Create flag (`uint32_t create_flags`) | Value | Effect |
|---|---|---|
| `SHUTTLE_CREATE_HUGEPAGES` | `0x1` | Ask for transparent huge pages (advice only) |
| `SHUTTLE_CREATE_HUGETLB_2MB` | `0x2` | Reserved 2 MB huge pages, or an error |
| `SHUTTLE_CREATE_HUGETLB_1GB` | `0x4` | Reserved 1 GB huge pages, or an error |
| `SHUTTLE_CREATE_STATS` | `0x8` | Counters in the segment (layout version 2) |
| `SHUTTLE_CREATE_ALIGNED_SPANS` | `0x10` | Every payload starts on a system page |
| `SHUTTLE_CREATE_FILE_BACKED` | `0x20` | Set by `shuttle_create_file`; never pass it yourself |

---

## Conventions

**Return values.** There are three shapes:

- Functions returning `shuttle_channel*` return `NULL` on failure and put the
  code in `int* err`. On success `*err` is `SHUTTLE_OK`. `err` may be `NULL`.
- Functions returning `int` return `SHUTTLE_OK` (0) or a negative code.
- `shuttle_read` returns a `long`: the payload length (zero or more), or a
  negative code.

**Test errors as `< 0`, not as `!= SHUTTLE_OK`.** One return in the ABI is
positive: `SHUTTLE_DROPPED` (1), from `shuttle_write`, and only when that call
passed `SHUTTLE_DROP_NEWEST`. It is not an error and it is not `SHUTTLE_OK`.
`< 0` is correct for every entry point.

**Blocking.** Calls that take `flags` block by default. `shuttle_write`,
`shuttle_read` and `shuttle_acquire_read` spin briefly and then park;
`shuttle_acquire_write` parks straight away. With `SHUTTLE_NONBLOCK` they return
`WOULD_BLOCK` instead. A blocking call can also end with `PEER_DEAD` (see
[Liveness](#liveness)).

**Roles.** A channel has one producer and one consumer. A handle has no role
until it is used. It becomes the producer on its first `shuttle_write` or
`shuttle_acquire_write`, and the consumer on its first `shuttle_read`,
`shuttle_acquire_read` or `shuttle_peek_next`. The library does not detect a
second producer or a second consumer. Having one is undefined behavior and will
corrupt the channel.

**Threads.** A handle is not thread-safe. To run both ends in one process, give
each thread its own handle (create one, then `shuttle_open` the other). One
exception is supported: a timer thread may call `shuttle_keepalive` on a handle
another thread is using.

---

## Sizing a channel

A message takes up more of the ring than its payload. This is its **frame**:

| Channel | Frame size for a payload of `len` bytes |
|---|---|
| default | `8 + len` |
| `SHUTTLE_CREATE_ALIGNED_SPANS` | `page + round_up(len, page)` |

`page` is the system page size: 4096 on x86-64 Linux, 16384 on Apple Silicon.
Let `F` be the frame size at `max_payload_bytes`.

| `capacity_bytes` | What you get |
|---|---|
| less than `F` | create fails with `CAPACITY_TOO_SMALL` |
| `F` (the minimum) | Works, but the two sides mostly take turns, and a large frame may need the extra step described below |
| `2 * F` (recommended minimum) | An empty ring always takes a frame at once. The producer can often fill one frame while the consumer reads another |
| `3 * F` | The producer can always place one more frame while the consumer holds one, if nothing else is queued |

Add more to absorb bursts. The segment itself is `capacity_bytes` plus the
header (see [Segment layout](#segment-layout)), and it never grows.

**The guarantee.** Any payload of at most `max_payload_bytes` goes through once
the consumer drains the ring. This holds even when one frame is larger than half
the ring.

**What happens below `2 * F`.** Frames are never split, so a frame needs one
contiguous run of free bytes. When the ring empties, its cursors can be sitting
mid-buffer, with neither the space before them nor the space after them long
enough. The producer then moves its `write` cursor back to 0, and the consumer's
next read or acquire attempt moves `read` to 0. After that the whole ring is
free.

- Blocking calls handle this for you.
- With `SHUTTLE_NONBLOCK`, that write returns `WOULD_BLOCK` even though the ring
  is empty. It succeeds once the consumer has made another read or acquire
  attempt, and that attempt may itself return `WOULD_BLOCK`.
- With `SHUTTLE_DROP_NEWEST`, that write is dropped (`SHUTTLE_DROPPED`).
- `shuttle_peek_next` is read-only and does not finish the step. A consumer that
  only polls `shuttle_peek_next` and never calls read or acquire can stall such
  a producer. Poll with `shuttle_acquire_read(..., SHUTTLE_NONBLOCK)` instead,
  or size the ring for two frames.

**Mixed library versions.** The step above lives in the producer. In 1.4.0 and
earlier an empty ring could refuse such a frame forever. Both sides then blocked
with fresh heartbeats and no error.

- A 1.4.0 or older *producer* still has that problem, whatever the consumer
  runs. Size the ring for two frames.
- A 1.4.0 or older *consumer* reads correctly from a newer producer. Its
  `shuttle_peek_next` can return `CORRUPT` between the producer's step and the
  consumer's next read. The channel is not damaged.

**Example.** For 1 MiB payloads with aligned spans on a 4 KiB page:
`F = 4096 + 1048576 = 1052672`, so ask for at least `2105344` bytes.

---

## Functions

### shuttle_create

```c
shuttle_channel* shuttle_create(const char* name, size_t capacity_bytes,
                                size_t max_payload_bytes, int* err);
```

Create and initialize a new channel in POSIX shared memory, with owner-only
permissions (`0600`). The name must not already exist. Readiness is published
last, so a peer that opens early waits instead of seeing a half-built header.

Identical to `shuttle_create_ex` with `create_flags = 0`. Always writes layout
version 1. Never blocks.

Errors:

- `INVALID_ARGS`: `name` is `NULL` or does not start with `/`, either size is 0,
  or the capacity is too large for any segment to have.
- `NAME_TOO_LONG`: over the platform limit. A name of just `/` also gets this
  code.
- `CAPACITY_TOO_SMALL`: one frame of `max_payload_bytes` does not fit. See
  [Sizing a channel](#sizing-a-channel).
- `EXISTS`: the name is taken.
- `SYS`: any other failure to create, size or map the object. On Linux this
  includes a name with a second `/` in it, and a segment larger than the free
  space in `/dev/shm`. Docker gives a container 64 MB there by default; raise it
  with `--shm-size`. The space is checked, not reserved, so if something else
  uses it up later, writing to the channel can still raise `SIGBUS`.

### shuttle_create_ex

```c
shuttle_channel* shuttle_create_ex(const char* name, size_t capacity_bytes,
                                   size_t max_payload_bytes,
                                   uint32_t create_flags, int* err);
```

`shuttle_create` plus the create flags. Unknown bits are masked off and never
stored in the segment; passing them is not an error.

- `SHUTTLE_CREATE_HUGEPAGES`: advise transparent huge pages with
  `madvise(MADV_HUGEPAGE)`. Advice only. It works on Linux where the kernel's
  shmem policy allows it, and does nothing elsewhere. The flag is stored in the
  segment, so `shuttle_open` gives the same advice for its own mapping.
- `SHUTTLE_CREATE_HUGETLB_2MB`, `SHUTTLE_CREATE_HUGETLB_1GB`: see
  [Explicit huge pages](#explicit-huge-pages-hugetlbfs).
- `SHUTTLE_CREATE_STATS`: see [Statistics](#statistics). Binaries older than
  v1.2 cannot open the segment.
- `SHUTTLE_CREATE_ALIGNED_SPANS`: see
  [Page-aligned payload spans](#page-aligned-payload-spans-shuttle_create_aligned_spans-v14).
  Binaries older than v1.4 cannot open the segment.

Errors: the `shuttle_create` set, plus `NO_HUGEPAGES` if a hugetlb request
cannot be met, and `INVALID_ARGS` if both hugetlb bits are set or a hugetlb name
contains a second `/`.

#### Explicit huge pages (hugetlbfs)

The two huge-page options sound alike and behave in opposite ways:

| | `HUGEPAGES` (transparent) | `HUGETLB_2MB` / `HUGETLB_1GB` |
|---|---|---|
| Mechanism | `madvise` on a normal shm mapping | The segment is a file on a hugetlbfs mount |
| If unavailable | Carries on with normal pages | Fails with `NO_HUGEPAGES`, creates nothing |
| Platforms | Linux; no-op elsewhere | Linux only; always `NO_HUGEPAGES` elsewhere |
| Setup | None | An operator reserves pages and mounts hugetlbfs |

**No silent fallback.** With no mount of that page size, no free reserved pages,
or no permission on the mount, you get `NO_HUGEPAGES` and nothing is left behind.
If you would rather have normal pages than an error, retry without the flag.

**Where the pages come from.** The library reads `/proc/mounts` and uses the
first `hugetlbfs` mount whose page size matches. A mount with no `pagesize=`
option uses the system default from `/proc/meminfo`. Mount points with spaces in
the path are skipped. The kernel reserves pages at `mmap` time, so an empty pool
fails at the mapping step, and the file is removed before the call returns.

**Naming.** Channel `/name` becomes the file `shuttle_name` on the mount.
`shuttle_open` and `shuttle_unlink` need no flag: they look in shared memory
first, then on every hugetlbfs mount. `EXISTS` is checked only within one of
those two places, so creating `/x` normally and again with a hugetlb flag gives
two unrelated channels. The shared-memory one then wins on open and on unlink,
and a second unlink removes the hugetlbfs file. Avoid reusing a name this way.
Names over 248 characters are legal for shared memory but too long for the
hugetlbfs file, and fail with `NO_HUGEPAGES`.

**Size.** The segment is rounded up to whole huge pages, so a 1 MB channel on
2 MB pages uses one full page. The capacity you asked for is still what the
channel uses.

**Combining.** `SHUTTLE_CREATE_STATS` and `SHUTTLE_CREATE_ALIGNED_SPANS` combine
freely. With `SHUTTLE_CREATE_HUGEPAGES` the explicit pages win and the advice is
skipped.

**Setup (Linux, as root).** Without this, expect `NO_HUGEPAGES`:

```sh
sysctl -w vm.nr_hugepages=64                        # reserve 64 x 2 MB
mkdir -p /dev/hugepages
mount -t hugetlbfs -o pagesize=2M none /dev/hugepages
grep -i huge /proc/meminfo && grep hugetlbfs /proc/mounts
```

To keep it across reboots, set `vm.nr_hugepages` in `/etc/sysctl.conf` and add
the mount to `/etc/fstab`. A non-root process also needs write permission on the
mount (`mount -o uid=,gid=,mode=`, or `chmod`). 1 GB pages usually have to be
reserved at boot with `hugepagesz=1G hugepages=N` on the kernel command line.

#### Page-aligned payload spans (`SHUTTLE_CREATE_ALIGNED_SPANS`, v1.4)

Every payload starts on a system page. The pointer from `shuttle_acquire_read`
or `shuttle_acquire_write` can then go straight to an API that requires
page-aligned host memory, such as `cudaHostRegister` or Metal's
`newBufferWithBytesNoCopy`. Without the flag you would need a bounce buffer.

Each message becomes:

```
[8-byte length][pad to page][payload][pad to page]
 ^ frame start                ^ frame start + page = the pointer you get
```

The frame size is `page + round_up(len, page)`. Every frame is a whole number of
pages and the data region starts on a page, so frame starts stay aligned across
wraps.

**The unit is the system page**, `sysconf(_SC_PAGESIZE)`. It is the same for
every process on the host, so it is not stored in the segment. It stays the
system page on a hugetlbfs segment too.

**Cost: padding.** The worst case is `2*page - 9` bytes per message, reached when
`len % page == 1`. That is 8183 bytes at a 4 KiB page: 0.016% of a 50 MB payload,
and more than 100 times the size of a 64-byte one. A 4 KiB payload uses 8 KiB of
ring. Use the flag for large payloads.

**Cost: older binaries.** An aligned segment's `data_offset` is rounded up to a
page. A binary built before v1.4 does not expect that offset and refuses the
segment with `CORRUPT`. This is deliberate: it would otherwise misread every
frame. The code is `CORRUPT` and not `BAD_VERSION` because the header layout, and
so the layout version, did not change.

`data_offset` for each combination:

| Flags | Header | 4 KiB page | 16 KiB page |
|---|---|---|---|
| `0x10` | v1, 1280 bytes | 4096 | 16384 |
| `0x18` (with `STATS`) | v2, 1536 bytes | 4096 | 16384 |

`HUGEPAGES`, `HUGETLB_*` and `STATS` all combine with it. The byte counters
still count payload bytes and never the padding.

### shuttle_open

```c
shuttle_channel* shuttle_open(const char* name, int* err);
```

Attach to an existing channel. Takes no flags. Everything it needs, including
the framing, is read from the segment.

The call waits up to 5 s in total for the creator to finish, then checks magic,
version and header geometry before using any other field. Two states count as
"not finished yet": an object that still has zero length, which is the moment
between the creator making it and sizing it, and a header whose readiness word
is not set. In 1.4.0 and earlier a zero-length object was reported as `CORRUPT`
at once, so an opener racing the creator could fail.

Blocks for at most those 5 s.

Errors:

- `INVALID_ARGS`: `name` is `NULL` or does not start with `/`.
- `NOT_FOUND`: no such segment. This is immediate; the call does not wait for a
  channel to be created.
- `INIT_TIMEOUT`: the object has a size, but readiness was not published in time.
- `BAD_MAGIC`: not a Shuttle segment.
- `BAD_VERSION`: a layout version other than 1 or 2.
- `CORRUPT`: the object is nonzero but smaller than a header (immediate), is
  still zero-length after 5 s, or has geometry that does not match its version
  and flags.
- `SYS`: the object could not be opened (for example, permission denied) or
  mapped. An over-long name also lands here, because `shuttle_open` does not
  check name length itself.

### shuttle_close

```c
void shuttle_close(shuttle_channel* ch);
```

Unmap the segment and free the handle. The name survives; use `shuttle_unlink`
to remove it. NULL-safe. Never fails.

Pointers from acquire calls on this handle are dead afterwards. An uncommitted
reservation is discarded. A message that was borrowed but not released stays
queued.

### shuttle_unlink

```c
int shuttle_unlink(const char* name);
```

Remove the name. Processes that already have the channel mapped keep working
until they close it. Looks in shared memory first, then on hugetlbfs mounts.

Returns `SHUTTLE_OK`, `INVALID_ARGS` (`NULL`, or does not start with `/`),
`NOT_FOUND` or `SYS`. Windows differs; see
[Platform differences](#platform-differences).

### shuttle_create_file / shuttle_open_file / shuttle_unlink_file

```c
shuttle_channel* shuttle_create_file(const char* path, size_t capacity_bytes,
                                     size_t max_payload_bytes,
                                     uint32_t create_flags, int* err);
shuttle_channel* shuttle_open_file(const char* path, int* err);
int shuttle_unlink_file(const char* path);
```

The same three lifecycle operations on a segment that lives in a file (v1.4).
Capacity is then bounded by the filesystem instead of by RAM or `/dev/shm`. All
other functions, `shuttle_close` included, work on the handle unchanged. See
[File-backed channels](#file-backed-channels-v14) for crash behavior, stale
files and durability.

- `path` must be absolute. The file is created exactly there, with mode `0600`.
- Shared-memory name limits do not apply. The filesystem's own limit does.
- `create_flags` accepts `HUGEPAGES`, `STATS` and `ALIGNED_SPANS`. A hugetlb bit
  is `INVALID_ARGS`. `SHUTTLE_CREATE_FILE_BACKED` is set for you.

Errors:

| Code | create | open | unlink |
|---|---|---|---|
| `INVALID_ARGS` | bad path, zero size, hugetlb bit | bad path | bad path |
| `CAPACITY_TOO_SMALL` | as `shuttle_create` | | |
| `EXISTS` | the file is there; it is never truncated | | |
| `NOT_FOUND` | the parent directory is missing | no such file | no such file |
| `NAME_TOO_LONG` | path over the filesystem's limit | same | same |
| `INIT_TIMEOUT`, `BAD_MAGIC`, `BAD_VERSION`, `CORRUPT` | | as `shuttle_open` | |
| `SYS` | anything else | anything else | anything else |

"Bad path" means `NULL`, empty or relative.

### shuttle_write

```c
int shuttle_write(shuttle_channel* ch, const void* data, size_t len, int flags);
```

Copy `len` bytes in as one message. `len` may be 0.

- `flags == 0`: block until there is space.
- `SHUTTLE_NONBLOCK`: return `WOULD_BLOCK` if there is no space now.
- `SHUTTLE_DROP_NEWEST`: never block; return `SHUTTLE_DROPPED` if there is no
  space now. See [Backpressure](#backpressure).

Errors:

- `INVALID_ARGS`: `ch` is `NULL`, `data` is `NULL` with `len != 0`, or this
  handle has an uncommitted `shuttle_acquire_write` reservation.
- `MSG_TOO_LARGE`: `len` is over the channel's `max_payload`. Returned at once,
  even from a blocking call.
- `WOULD_BLOCK`: non-blocking, and no contiguous run is long enough now. On a
  small ring this can happen even when it is empty; see
  [Sizing a channel](#sizing-a-channel).
- `PEER_DEAD`: blocking, and the consumer's heartbeat went stale.
- `SYS`.

### shuttle_read

```c
long shuttle_read(shuttle_channel* ch, void* out, size_t cap, int flags);
```

Copy the next message into `out` and remove it from the queue. Returns the
payload length.

- If the message is larger than `cap`, returns `MSG_TOO_LARGE` and **the message
  stays queued**, as if the call had not been made. `shuttle_peek_next` gives its
  size. If you already held it from `shuttle_acquire_read`, you still do.
- If a borrow is already outstanding, `shuttle_read` copies that message and
  releases it. The pointer from the earlier `shuttle_acquire_read` is then dead.

Errors: `INVALID_ARGS` (`ch` is `NULL`, `out` is `NULL` with `cap != 0`, or
`SHUTTLE_DROP_NEWEST` was passed), `MSG_TOO_LARGE`, `WOULD_BLOCK` (non-blocking
and empty), `PEER_DEAD` (blocking, empty, and the producer's heartbeat went
stale), `CORRUPT` (the length in the segment is impossible), `SYS`.

### shuttle_acquire_write

```c
int shuttle_acquire_write(shuttle_channel* ch, void** ptr, size_t len, int flags);
```

Reserve a contiguous span of `len` bytes in the segment and return a pointer to
it. Fill it in place, then call `shuttle_commit_write`. Nothing is visible to the
consumer until then.

One reservation per handle. There is no cancel: end it with
`shuttle_commit_write` or by closing the handle. A reservation lives in the
producer's own process, so a producer that dies holding one leaves nothing
behind in the channel.

Errors: `INVALID_ARGS` (`ch` or `ptr` is `NULL`, a reservation is already
outstanding, or `SHUTTLE_DROP_NEWEST` was passed), `MSG_TOO_LARGE`,
`WOULD_BLOCK`, `PEER_DEAD`, `SYS`, all as for `shuttle_write`.

### shuttle_commit_write

```c
int shuttle_commit_write(shuttle_channel* ch, size_t actual_len);
```

Publish the reservation. `actual_len` may be less than the reserved length, and
the unused part goes back to the ring. Committing 0 publishes an empty message,
which the consumer will receive.

Errors: `INVALID_ARGS` if `ch` is `NULL`, there is no active reservation, or
`actual_len` is over the reserved length. In the last case the reservation stays
active. Also `SYS`.

### shuttle_acquire_read

```c
int shuttle_acquire_read(shuttle_channel* ch, const void** ptr, size_t* len, int flags);
```

Borrow the next message in place. `*ptr` points into the segment and `*len` is
the payload length. The payload is always contiguous. End the borrow with
`shuttle_release_read`.

**Calling it again before releasing is safe.** It returns `SHUTTLE_OK` with the
same pointer and length, and moves nothing. The write side is different: a second
`shuttle_acquire_write` is `INVALID_ARGS`. (See E5 in
[EXPERIMENTS.md](EXPERIMENTS.md#e5--shuttle_acquire_read-idempotence-observation-not-a-benchmark).)

It follows that you cannot reach message N+1 while holding N. Use
`shuttle_peek_next` to learn that N+1 is there and how big it is.

Errors: `INVALID_ARGS` (`ch`, `ptr` or `len` is `NULL`, or `SHUTTLE_DROP_NEWEST`
was passed), `WOULD_BLOCK`, `PEER_DEAD`, `CORRUPT`, `SYS`, as for `shuttle_read`.

### shuttle_release_read

```c
int shuttle_release_read(shuttle_channel* ch);
```

End the borrow and free its bytes for the producer. The pointer is dead after
this call.

Errors: `INVALID_ARGS` if `ch` is `NULL` or there is no active borrow. Also
`SYS`.

### shuttle_peek_next

```c
int shuttle_peek_next(shuttle_channel* ch, size_t* len_out);
```

**Peeking at the next message** (v1.4). Reports whether the next *un-borrowed*
message has been committed, and its payload length. Never blocks, copies
nothing, moves no cursor, and does not touch an outstanding borrow. There is no
`flags` argument.

It works with no borrow or one borrow outstanding. The second case is the reason
it exists: size a destination or queue work for N+1 while still holding N.

```c
const void* p; size_t n;
shuttle_acquire_read(ch, &p, &n, 0);
size_t next = 0;
if (shuttle_peek_next(ch, &next) == SHUTTLE_OK) {
    /* N+1 is committed and is `next` bytes long. */
}
consume(p, n);
shuttle_release_read(ch);
```

- `SHUTTLE_OK`: `*len_out` is the length. This answer stays true.
- `WOULD_BLOCK`: nothing beyond the current borrow is committed yet. This is the
  ordinary "not here yet" and may be out of date at once. The bindings map it to
  `None` (Python) and `Ok(None)` (Rust).
- `INVALID_ARGS`: `ch` or `len_out` is `NULL`.
- `CORRUPT`: the length in the segment is impossible.
- `SYS`.

Peek alone does not keep a small ring moving. See
[Sizing a channel](#sizing-a-channel).

### shuttle_keepalive

```c
void shuttle_keepalive(shuttle_channel* ch);
```

Bump this side's heartbeat without transferring data. Call it when a side may go
quiet for longer than 5 s; see [Liveness](#liveness). NULL-safe. Never fails.

Before its first read or write a handle has no role, so the call bumps **both**
heartbeats. That covers a slow start, such as loading a model before the first
read. Do not call it on a handle that only observes the channel, for example one
opened for `shuttle_get_stats`: it would hide a dead peer.

### shuttle_get_stats

```c
typedef struct shuttle_stats {
    uint64_t msgs_written;
    uint64_t bytes_written;
    uint64_t msgs_dropped;
    uint64_t msgs_read;
    uint64_t bytes_read;
} shuttle_stats;

int shuttle_get_stats(shuttle_channel* ch, shuttle_stats* out);
```

Copy the segment's counters into `*out` (v1.2). Any handle may call it,
including one in a third process that only opened the channel. It takes no role.
Never blocks. See [Statistics](#statistics) for what each field counts.

Errors: `INVALID_ARGS` (`ch` or `out` is `NULL`), `NO_STATS` (the channel was
created without `SHUTTLE_CREATE_STATS`), `SYS`.

---

## Error codes

| Value | Name | When |
|---|---|---|
| **1** | **`SHUTTLE_DROPPED`** | **Not an error.** A `SHUTTLE_DROP_NEWEST` write found no space and dropped its message |
| 0 | `SHUTTLE_OK` | Success |
| -1 | `SHUTTLE_ERR_INVALID_ARGS` | `NULL` argument, malformed name or path, zero size, a flag the call refuses, or misuse such as a second write reservation or a release without a borrow |
| -2 | `SHUTTLE_ERR_NAME_TOO_LONG` | create: name over the shared-memory limit, or just `/`. File calls: path over the filesystem's limit |
| -3 | `SHUTTLE_ERR_EXISTS` | create: the name or file already exists |
| -4 | `SHUTTLE_ERR_NOT_FOUND` | open, unlink: no such segment. `shuttle_create_file`: no parent directory |
| -5 | `SHUTTLE_ERR_SYS` | Unexpected system call failure, or an internal exception such as out of memory. `errno` may help but is not guaranteed to be set |
| -6 | `SHUTTLE_ERR_BAD_MAGIC` | open: not a Shuttle segment |
| -7 | `SHUTTLE_ERR_BAD_VERSION` | open: unknown layout version |
| -8 | `SHUTTLE_ERR_CAPACITY_TOO_SMALL` | create: capacity below one maximum frame |
| -9 | `SHUTTLE_ERR_INIT_TIMEOUT` | open: the creator did not finish within 5 s |
| -10 | `SHUTTLE_ERR_CORRUPT` | open: size or geometry fails validation. Read, acquire or peek: impossible frame length |
| -11 | `SHUTTLE_ERR_MSG_TOO_LARGE` | write: payload over `max_payload`. `shuttle_read`: buffer too small, and the message stays queued |
| -12 | `SHUTTLE_ERR_WOULD_BLOCK` | The call cannot proceed right now |
| -13 | `SHUTTLE_ERR_PEER_DEAD` | A blocking call gave up because the peer's heartbeat went stale |
| -14 | `SHUTTLE_ERR_NO_HUGEPAGES` | `shuttle_create_ex`: reserved huge pages could not be provided |
| -15 | `SHUTTLE_ERR_NO_STATS` | `shuttle_get_stats`: the segment has no counters |

The constants are checked against the C++ `shuttle::Err` values at compile time,
so the two cannot drift.

---

## Channel lifecycle

- **create, open.** One process creates the channel. Any number may open it, but
  only one may write and only one may read. Extra handles can still call
  `shuttle_get_stats`. The creator can take either role.
- **close** frees the local handle. **unlink** removes the name. You need both:
  a name that is never unlinked stays until reboot, or for good if it is a file.
- **Names** start with `/`, have at least one more character, and are at most
  30 characters on macOS and 254 on Linux, counting the `/`.
- **Size is fixed** at creation.
- **Restarting one side.** Roles are not recorded in the segment. After a peer
  exits or crashes, a new process can open the same channel and take over that
  role. The queue continues where it was. A message the old consumer borrowed
  but did not release is delivered again. Make sure the old process is really
  gone first.

---

## Zero-copy borrow rules

- **Validity.** A pointer from `shuttle_acquire_read` is valid until the message
  is released, by `shuttle_release_read` or by a `shuttle_read` on the same
  handle. A pointer from `shuttle_acquire_write` is valid until
  `shuttle_commit_write`. `shuttle_close` ends both. After that the peer may
  reuse the bytes.
- **One at a time.** At most one borrow and one reservation per handle.
- **Contiguous.** A payload is never split across the end of the ring, so you can
  expose it as a slice, `memoryview` or NumPy array with no copy.
- **Alignment.** By default none is guaranteed. A payload starts 8 bytes into its
  frame, and frames are packed back to back. Use
  `SHUTTLE_CREATE_ALIGNED_SPANS` for page alignment.
- **Holding a borrow for a long time.** The producer sees no heartbeat from a
  consumer that is busy with a borrow. If the ring fills, its blocking write
  returns `PEER_DEAD` after 5 s. Call `shuttle_keepalive` while you work.

---

## Backpressure

The default is a v1 guarantee: **Shuttle never drops a message.** A full ring
blocks the producer or returns `WOULD_BLOCK`. Nothing queued is overwritten.

### Drop-newest policy (`SHUTTLE_DROP_NEWEST`, v1.3)

For callers who would rather lose a sample than stall, such as telemetry or live
video:

| `flags` when there is no space | Result |
|---|---|
| `0` | Blocks until space, or `PEER_DEAD` |
| `SHUTTLE_NONBLOCK` | `WOULD_BLOCK`; not written |
| `SHUTTLE_DROP_NEWEST` | `SHUTTLE_DROPPED`; discarded and counted |
| both | Same as `SHUTTLE_DROP_NEWEST` |

- It applies to that one call. There is no channel-wide setting.
- It never blocks, so it never returns `PEER_DEAD`. If the consumer is dead, the
  ring stays full and writes drop.
- It drops the message you just passed. Queued messages are untouched, and the
  consumer sees an in-order sequence of the messages that were accepted.
- An oversize payload is still `MSG_TOO_LARGE`, not a drop.
- Read and acquire calls refuse the flag with `INVALID_ARGS`.
- Drops are counted in `msgs_dropped` if the channel has
  `SHUTTLE_CREATE_STATS`. Without it they still happen, uncounted.

```c
int rc = shuttle_write(ch, frame, len, SHUTTLE_DROP_NEWEST);
if (rc < 0) return rc;                  /* real error */
if (rc == SHUTTLE_DROPPED) ++dropped;   /* consumer is behind; frame is gone */
```

### Freshness without dropping: drain-to-latest

`SHUTTLE_DROP_NEWEST` keeps the oldest messages. A consumer that wants the newest
one can drain the queue and keep the last:

```c
const void* p; size_t n;
int have = 0;
while (shuttle_acquire_read(ch, &p, &n, SHUTTLE_NONBLOCK) == SHUTTLE_OK) {
    memcpy(latest, p, n);               /* copy: the borrow ends at release */
    latest_len = n; have = 1;
    shuttle_release_read(ch);
}
if (have) process(latest, latest_len);
```

This is the recommended pattern for freshness. The consumer decides what is
stale, and backpressure still applies if it stops draining.
[ROADMAP.md](ROADMAP.md#overwrite-oldest-backpressure) explains why the library
does not offer overwrite-oldest.

---

## Liveness

Each side has a heartbeat counter in the segment. It goes up when a message is
committed (producer) or released (consumer), on each iteration of a blocked wait,
and on `shuttle_keepalive`. Nothing else moves it. In particular, acquiring,
peeking, and calls that return `WOULD_BLOCK` or `SHUTTLE_DROPPED` do not.

A blocked call wakes at least every 100 ms and looks at the peer's heartbeat. If
it has not moved for 5 s, the call returns `PEER_DEAD`. Only time spent watching
counts, so a process that was stopped or suspended does not come back and declare
a live peer dead. Non-blocking calls never
return it. Messages committed before the producer died can still be read;
`PEER_DEAD` comes only once the queue is empty.

The library cannot tell a dead peer from a quiet one. All of these also give
`PEER_DEAD`:

- **The peer has not arrived yet.** A blocking read on a channel nobody has
  written to fails after 5 s.
- **The peer is idle** for over 5 s with no `shuttle_keepalive`.
- **The peer is working on a borrow** for over 5 s without `shuttle_keepalive`,
  while the ring is full.

`PEER_DEAD` does not close anything. You can call again. Until the heartbeat
moves, the retry fails straight away without another 5 s wait. If the peer comes
back, the channel carries on.

The 5 s threshold is fixed in the C ABI. The C++ `Producer` and `Consumer`
constructors in `spsc.hpp` take it as a parameter. It is a per-process setting
and is not stored in the segment.

---

## File-backed channels (v1.4)

`shuttle_create_file` puts the segment in an ordinary file. A shared-memory
segment is bounded by RAM and by `/dev/shm`. A file is bounded by the filesystem,
and the page cache decides what stays in memory. That suits a large backing store
read through a small window, such as streamed weights or a KV cache.
[EXPERIMENTS.md](EXPERIMENTS.md#worked-example-handing-a-large-kv--prefix-cache-to-an-inference-sidecar)
has a worked example.

The segment itself has the same format as a shared-memory one: same header,
framing and cursors.

These are separate functions, not a flag on `shuttle_create_ex`, because a path
and a shared-memory name cannot be told apart by looking at them (`/tmp/cache`
could be either). `shuttle_open` never looks for files, and `shuttle_open_file`
never looks in shared memory.

### Crash story

- **Heartbeats** work the same. A blocked call returns `PEER_DEAD` when the peer
  dies, both mid-reservation and while holding the header's mutex
  (`tests/filebacked_test.cpp`, cases c and d).
- **Parking** holds no lock on either backing, so a peer killed while it sleeps
  leaves nothing to repair.

Creating a file larger than the free space fails with `SYS`; see
[shuttle_create](#shuttle_create). Do not shrink or truncate the file while a channel is open on it. Any process
that touches a page past the new end is killed by `SIGBUS`.

### Stale files, and the recovery recipe

A file survives a reboot and a shared-memory object does not. A file can
therefore be left over from an earlier run, with a valid header and no live peer.

- `shuttle_open_file` makes the same checks as `shuttle_open`. A file that is not
  a channel is refused with `INIT_TIMEOUT` (after 5 s), `BAD_MAGIC`,
  `BAD_VERSION` or `CORRUPT`. An empty file takes 5 s to be refused with
  `CORRUPT`. A leftover *channel* passes the checks and opens.
- `shuttle_create_file` refuses an existing file with `EXISTS` and never
  truncates it. It cannot know whether a live peer still has it mapped.

Startup code that owns the path should remove the file first:

```c
int rc = shuttle_unlink_file("/var/lib/app/chan.seg");
if (rc != SHUTTLE_OK && rc != SHUTTLE_ERR_NOT_FOUND) return rc;
ch = shuttle_create_file("/var/lib/app/chan.seg", cap, maxp, 0, &err);
```

Do not do this unless you are sure no peer is running. A process that still has
the old file mapped would be left on a segment nobody else can reach.

### Durability is an explicit non-goal

The library never calls `msync`. After a crash of the machine, the file holds
whatever the kernel had written back, with no ordering between payload bytes and
cursors. Do not resume from it. Treat the contents as meaningful only while the
system stays up.

### Residency, honestly

A channel larger than RAM is allowed, because the kernel can write pages back and
drop them. It will not always have done so. A ring the producer has just filled
is made of dirty file pages, and they stay in memory until the kernel evicts
them. In `tests/filebacked_test.cpp` case b, streaming 512 MB through a 256 MB
channel with at most 8 messages in flight took the process from 8 MB to 265 MB of
RSS (ASan build, idle machine). Size the channel for the window you want.

### Prefetch on file-backed channels (`MADV_WILLNEED`, automatic)

On a file-backed channel the consumer advises the kernel about committed messages
it has not read yet, so their pages can be loaded early. It does this after each
successful acquire and just before parking. There is nothing to call or turn on.

- It is advice (`posix_madvise(POSIX_MADV_WILLNEED)` on Linux,
  `madvise(MADV_WILLNEED)` on macOS). The result is ignored and nothing depends
  on it.
- Shared-memory channels never do it. They pay one predictable branch per
  acquire.
- It covers only committed data beyond the current borrow, never free space.
- **It has not been shown to be faster.** On the one host measured it cost about
  25 µs per acquire and gave no overall gain. That host had fast storage and 8 MiB
  of read-ahead, so the result is inconclusive for slow disks. See
  [E4](EXPERIMENTS.md#e4--madv_willneed-prefetch-on-a-cold-page-cache).

### Combining flags

| Stored flags | Result |
|---|---|
| `0x20` | v1 header, ordinary framing |
| `0x28` (with `STATS`) | v2 header with counters |
| `0x30` (with `ALIGNED_SPANS`) | Page-aligned payloads |
| `0x21` (with `HUGEPAGES`) | Transparent huge page advice, where the kernel accepts it |
| `HUGETLB_2MB` / `HUGETLB_1GB` | `INVALID_ARGS`: a hugetlbfs mount and your path are two different places |

### The `0x20` asymmetry

`SHUTTLE_CREATE_FILE_BACKED` is the one create flag you never pass. Call
`shuttle_create_file` and it is set for you. If you pass it to
`shuttle_create_ex` it is masked off, like any unknown bit. It is stored in the
segment so that tools and peers can see how the channel was made; an opener's
only use of it is to turn on prefetch.

---

## Statistics

Create the channel with `SHUTTLE_CREATE_STATS` and read the counters with
`shuttle_get_stats`. They live in the segment, so every process sees the same
values.

| Field | Written by | Counts |
|---|---|---|
| `msgs_written` | producer | Messages committed |
| `bytes_written` | producer | Payload bytes committed |
| `msgs_dropped` | producer | Messages discarded by `SHUTTLE_DROP_NEWEST`. Not included in `msgs_written` |
| `msgs_read` | consumer | Messages released |
| `bytes_read` | consumer | Payload bytes released |

- **Payload bytes only.** The 8-byte length and any page padding are not counted.
  On an aligned channel, more of the ring is in use than
  `bytes_written - bytes_read` suggests.
- **Exactness.** Each counter is exact and only goes up. The five are not read as
  one atomic snapshot, so while traffic flows one may lag another. Once both
  sides stop, the totals agree.
- **Cost.** Each counter has one writer and is updated with a relaxed load and
  store. The two sides use separate cache lines.
- **Without the flag** `shuttle_get_stats` returns `NO_STATS`, and nothing is
  counted.

---

## Segment layout

A header, then the data region at byte offset `data_offset`. Everything is a
fixed-width value or a byte offset, never a pointer, because each process maps
the segment at a different address. Field offsets are frozen.

| Part | Fields | Written by |
|---|---|---|
| Identity | `magic`, `version`, `flags`, `data_offset`, `data_capacity`, `max_payload`, `init_state` | creator, once |
| Cursors | `write`, `watermark` | producer |
| | `read` | consumer |
| Park flags | `producer_waiting`, `consumer_waiting` | each its own side |
| Heartbeats | `producer_heartbeat`, `consumer_heartbeat` | each its own side |
| Park block | one process-shared mutex, two condition variables | whichever side parks or wakes |
| Counters (layout 2 only) | `msgs_written`, `bytes_written`, `msgs_dropped` | producer |
| | `msgs_read`, `bytes_read` | consumer |

Each cursor, park flag and heartbeat has its own 128-byte line. If
`write >= read`, the queued data is `[read, write)`. Otherwise it is
`[read, watermark)` followed by `[0, write)`, and the second part can be empty
for a moment (see [Sizing a channel](#sizing-a-channel)).

| Layout version | Header size (Linux, macOS) | Written when |
|---|---|---|
| 1 | 1280 bytes | default |
| 2 | 1536 bytes | `SHUTTLE_CREATE_STATS` |

`data_offset` equals the header size, rounded up to a page if
`SHUTTLE_CREATE_ALIGNED_SPANS` is set. In a version 1 segment the counter bytes
do not exist; that space is already data.

### What an opener ignores and what it checks

**Unknown flag bits are ignored.** The creator writes `flags` once and masks it
to the bits it implements. An older opener can therefore attach to a segment with
a newer flag it does not know.

That rule is only safe for flags an old reader can do nothing about. A flag that
changes how bytes are laid out must also change something the opener checks
exactly:

| Flag | What it changes | An older opener reports |
|---|---|---|
| `SHUTTLE_CREATE_STATS` | Header size, so the layout version | `BAD_VERSION` |
| `SHUTTLE_CREATE_ALIGNED_SPANS` | Framing, so `data_offset` | `CORRUPT` |
| All others | Nothing an opener must act on | Opens normally |

---

## ABI versions

The eleven functions from v1 are frozen: `shuttle_create`, `shuttle_open`,
`shuttle_close`, `shuttle_unlink`, `shuttle_write`, `shuttle_read`,
`shuttle_acquire_write`, `shuttle_commit_write`, `shuttle_acquire_read`,
`shuttle_release_read` and `shuttle_keepalive`. Later versions only add symbols
and flag bits, so `SHUTTLE_ABI_VERSION` stays `1` and old binaries keep working.

| ABI | Added | First release |
|---|---|---|
| v1.1 | `shuttle_create_ex`, `SHUTTLE_CREATE_HUGEPAGES` | 1.1.0 |
| v1.2 | `shuttle_get_stats`, `shuttle_stats`, `SHUTTLE_CREATE_STATS`, `SHUTTLE_CREATE_HUGETLB_2MB`, `SHUTTLE_CREATE_HUGETLB_1GB`, `SHUTTLE_ERR_NO_HUGEPAGES`, `SHUTTLE_ERR_NO_STATS` | 1.4.0 |
| v1.3 | `SHUTTLE_DROP_NEWEST`, `SHUTTLE_DROPPED` | 1.4.0 |
| v1.4 | `shuttle_create_file`, `shuttle_open_file`, `shuttle_unlink_file`, `shuttle_peek_next`, `SHUTTLE_CREATE_ALIGNED_SPANS`, `SHUTTLE_CREATE_FILE_BACKED` | 1.4.0 |

---

## Platform differences

| | Linux | macOS | Windows (experimental) |
|---|---|---|---|
| Name limit, counting `/` | 254 | 30 | 254 |
| Crash recovery | Heartbeat | Heartbeat | Heartbeat, not crash-tested |
| `shuttle_unlink` | Removes the name | Removes the name | Only reports whether the name exists |
| When the name goes away | At unlink | At unlink | When the last handle closes |
| hugetlb flags | Supported | `NO_HUGEPAGES` | `NO_HUGEPAGES` |
| File-backed channels | Supported | Supported | `SYS` (arguments are still checked first) |

On Windows `long` is 32 bits, so `shuttle_read` cannot report a length of 2 GiB
or more. Use `shuttle_acquire_read` for payloads that large. Windows is compile-
and smoke-tested only; see [ROADMAP.md](ROADMAP.md#windows-to-parity).

---

## Language bindings

Packages for both languages live in `bindings/` and cover the full v1.4 surface.
Their READMEs are the reference:
[Python](../bindings/python/README.md), [Rust](../bindings/rust/README.md). What
follows is how each one treats the borrow rules above.

**Python** (`shuttle-ipc`, cffi). A borrow is exposed as a `memoryview` over the
segment, with no copy:

```python
with consumer.acquire_read() as payload:
    arr = np.frombuffer(payload, dtype=np.uint8)   # still no copy
    total = arr.sum()                              # use it inside the block
```

Python cannot enforce the borrow lifetime. The package invalidates its view on
release, so later use raises. An object that made its own reference, such as the
NumPy array above, still points into the segment after the block ends. The
package also refuses a second acquire with `InvalidArgs`, where the C call would
return the same message again. `Channel.peek_next()` returns the length or
`None`.

**Rust** (`shuttle-sys` and `shuttle`). `Consumer::acquire_read(&mut self)`
returns a `Borrowed<'_>` that releases on drop. Using a slice after the release,
or acquiring twice, does not compile. For the same reason you cannot call
`Consumer::peek_next` while holding a borrow, so `Borrowed` has its own
`peek_next`. Both return `Result<Option<u64>>`.

The smaller wrappers under `tests/ffi/` are the project's ABI conformance tests.
