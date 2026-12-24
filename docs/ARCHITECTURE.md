# Architecture

How Shuttle works inside, and why it is built this way. For what each function
does, read [API.md](API.md). For numbers, read [EXPERIMENTS.md](EXPERIMENTS.md).

Contents:

- [Overview](#overview)
- [Why one producer and one consumer](#why-one-producer-and-one-consumer)
- [The ring: a BipBuffer](#the-ring-a-bipbuffer)
- [Memory ordering](#memory-ordering)
- [Waiting: spin, then park](#waiting-spin-then-park)
- [Liveness and crash recovery](#liveness-and-crash-recovery)
- [Segment layout and versions](#segment-layout-and-versions)
- [Where a segment can live](#where-a-segment-can-live)
- [The platform layer](#the-platform-layer)
- [C ABI freeze](#c-abi-freeze)
- [What the tests establish](#what-the-tests-establish)
- [Reading the benchmark](#reading-the-benchmark)
- [Source map](#source-map)

## Overview

A channel is one shared memory object, called a **segment**. It holds a small
header and a ring buffer. Each process maps the segment into its own address
space, usually at a different address, so the segment stores byte offsets and
never pointers.

```
 producer process                                      consumer process
 ----------------                                      ----------------
 acquire_write ----> reserve space ---+
 fill the span                        |
 commit_write  ----> publish "write"  |
                                      v
                 +--------+---------------------------+
   shared memory | header | ring buffer (data region) |
                 +--------+---------------------------+
                                      |
                                      +---> acquire_read: get a pointer
                                            use the bytes in place
                     publish "read"   <---- release_read: free the space
```

`acquire_write` returns a pointer into the ring, so the producer can build its
payload directly in shared memory. `acquire_read` returns a pointer to the same
bytes. That is the zero-copy path. `shuttle_write` and `shuttle_read` are
convenience calls that copy from and to a buffer you own, one `memcpy` per side.

## Why one producer and one consumer

SPSC means single producer, single consumer. With one process on each side, every
shared variable that moves data has exactly one writer. That has three effects:

- Updates are plain atomic stores. No compare-and-swap loops and no locks are
  needed on the data path.
- A stale view is always safe. If one side reads an old value of the other's
  cursor, it sees less free space or less data than there really is. It may wait
  when it did not need to, but it cannot corrupt anything.
- The correctness argument is short enough to write down in full, and it is, in
  `include/shuttle/spsc.hpp`.

Two-way traffic uses two channels. A pipeline of several processes uses one
channel per link. Many-producer and publish/subscribe channels are out of scope.

A C handle has no role when you open it. It becomes a producer on its first write
call or a consumer on its first read or peek call. The library does not stop a second
process from taking a role that is already taken, so that part is up to the
application.

## The ring: a BipBuffer

A plain ring buffer splits a message in two when it reaches the end. Then there is
no single pointer to give the consumer, and zero-copy is lost. A **BipBuffer**
(bipartite buffer) never splits: if a message does not fit in the space left at
the end, the whole message goes to offset 0.

Three offsets describe the state:

| Cursor | Written by | Meaning |
|---|---|---|
| `write` | producer | end of the committed data |
| `watermark` | producer | end of valid data before the last wrap |
| `read` | consumer | start of the unread data |

```
 linear (write >= read): unread data is [read, write)

   0            read                write            capacity
   |   free      |######## A ########|      free      |

 wrapped (write < read): unread data is [read, watermark), then [0, write)

   0          write        read             watermark  capacity
   |### B ####|    free     |###### A #######|  unused  |
```

**Frames.** Each message is stored as an 8-byte little-endian length followed by
the payload. Reservations cover the whole frame, so a readable run always starts
at a message boundary.

**Wrapping.** When the frame does not fit after `write` but does fit before
`read`, the producer sets `watermark` to the old `write` and sets `write` to the
end of the new frame at the start of the ring. In the wrapped state `write` must
stay strictly below `read`, because `write == read` means empty.

**Handoff.** When the consumer reaches `watermark`, region A is finished. It sets
`read` to 0 and carries on with region B. This is one store to a cursor only the
consumer writes, so the producer sees either the old state or the new one.

**Empty rewind.** An empty ring can come to rest at any offset `x`, with
`read == write == x`. If the next frame is larger than half the capacity, it may
fit neither in `[x, capacity)` nor in `[0, x)`. Reading more would not help,
because there is nothing left to read. In that case the producer publishes a wrap
that carries no data: `watermark = x`, then `write = 0`. The consumer's next read
attempt does the normal handoff, `read` becomes 0, and the whole ring is free.
`shuttle_peek_next` is read-only and does not complete this step. Versions
before 1.4.0 had no rewind, and both sides could block forever in this state.

**Sizing.** A channel is refused at creation unless its capacity can hold one
frame of the largest payload (`max_payload + 8` bytes by default). With that
check and the empty rewind, any payload up to `max_payload` goes through as long
as the consumer keeps reading. Room for two or more of the largest frames is a
throughput recommendation, not a correctness requirement: with room for only one,
the two sides have to take turns.

**When the ring is full,** a blocking write waits. A `SHUTTLE_NONBLOCK` write
returns `SHUTTLE_ERR_WOULD_BLOCK`. A message is discarded only if the caller
passed `SHUTTLE_DROP_NEWEST` on that call. Queued messages are never overwritten.

The ring logic exists twice on purpose. `bipbuffer.hpp` is a single-threaded
version with plain integers, which is easy to test on its own. `spsc.hpp` is the
same protocol on atomic cursors in shared memory.

## Memory ordering

This is a summary. The normative text is the MEMORY-ORDERING CONTRACT comment at
the top of [`include/shuttle/spsc.hpp`](../include/shuttle/spsc.hpp). If the two
ever disagree, that comment is right.

| Edge | Store | Load on the other side | What it guarantees |
|---|---|---|---|
| Publish a payload | producer stores `write` (release) | consumer loads `write` (acquire) | the payload bytes are visible before the consumer reads them |
| Publish a wrap | `watermark` (relaxed), then `write` (release) | `write` (acquire), then `watermark` (relaxed) | a consumer that sees the wrap also sees its watermark |
| Free space | consumer stores `read` (release) | producer loads `read` (acquire) | the consumer is done with the bytes before they are reused |

An empty rewind uses the same pair of stores as a wrap, so it adds no new rule.
Peeking reuses the consumer's loads and stores nothing. The statistics counters
are relaxed, have one writer each, and are never used to make a decision.

## Waiting: spin, then park

`shuttle_write` and `shuttle_read` retry up to 256 times, then **park**: the
process sleeps until its peer wakes it. (`shuttle_acquire_write` goes straight to
parking.) An idle blocked peer therefore uses almost no CPU.

The danger with sleeping is a lost wakeup: the waiter checks, finds nothing, and
goes to sleep just as the other side publishes. Shuttle prevents that with
Dekker's pattern. Each side stores first, then runs a full fence, then loads:

```
 waiter                          signaler
 ------                          --------
 waiting = 1                     cursor = new value   (release)
 fence (seq_cst)                 fence (seq_cst)
 check the cursors again         read the waiting flag
 sleep only if still blocked     wake the peer only if it is set
```

At least one side must see the other's store. Either the waiter notices the new
cursor and stays awake, or the signaler notices the flag and sends a wake.

When the peer is not parked, publishing costs one fence and one relaxed load on
top of the store. There is no system call.

Every sleep also has a 100 ms limit, after which the waiter checks everything
again. This is a second safety net, and it is where dead peers are noticed.

## Liveness and crash recovery

**Heartbeats** are the main mechanism on every platform. Each side has a counter
in the segment. It goes up on each commit or release, on every pass through the
parking loop, and on `shuttle_keepalive`. A blocked side samples its peer's
counter. If it has not moved for 5 seconds, the call returns
`SHUTTLE_ERR_PEER_DEAD`.

Consequences worth knowing:

- A live peer that makes no Shuttle calls for 5 seconds looks dead to a blocked
  one. It must call `shuttle_keepalive` in the meantime. On a
  handle that has not read or written yet, that call vouches for both sides.
- A peer that never attached looks the same as one that died. A read on a new
  channel with no producer returns `PEER_DEAD` after 5 seconds.
- Only blocked calls can report `PEER_DEAD`. Non-blocking calls never do.
- The threshold is a constructor argument in C++. The C ABI always uses 5 seconds.
- Messages committed before a producer died can still be read. The consumer looks
  for data before it looks at the heartbeat.

**A crash cannot expose half a message.** A reservation is private to the
producer's process until it commits, so a producer killed while filling a span
leaves the shared state as it was.

**A crash while parked leaves nothing behind.** A waiter sleeps on the address of
the peer's cursor and holds no lock, so there is nothing to repair:

| Platform | How a waiter sleeps |
|---|---|
| Linux | `futex` |
| macOS | `os_sync_wait_on_address` (14.4+) |
| Windows (experimental) | `WaitOnAddress`; not covered by crash tests |

Before 1.4.0, Linux used the process-shared mutex and condition variables in the
header. The mutex was robust, so a peer dying with the lock held was recoverable.
Condition variables have no robust form. In glibc, a waiter killed inside
`pthread_cond_timedwait` stays counted, and a later `pthread_cond_signal` can wait
for it forever. A consumer that was killed while idle and then restarted could
therefore hang its producer, even in a non-blocking write.
`tests/park_kill_test.cpp` repeats that kill for both sides.

The header still holds and initializes those objects, because the layout is frozen
and an older process on the other end still uses them. A pair with one old and one
new library works, but wakes only on the 100 ms timeout.

**Laptops that sleep.** On Linux and macOS, the clock behind the heartbeat limit
stops while the machine is suspended, as the parking timeout does. A suspended
machine does not wake up and declare a live peer dead. This was a bug on macOS,
fixed in 1.4.0 (see E7 in [EXPERIMENTS.md](EXPERIMENTS.md)). The limit also counts
only silence that a blocked call observed, so a process that was itself stopped
does not blame its peer for the time it missed.

## Segment layout and versions

The header is a fixed structure (`ChannelHeader` in `header.hpp`). Each cursor,
flag and heartbeat has its own 128-byte line, so the two processes do not slow
each other down by writing to the same cache line. 128 bytes is the line size on
Apple silicon, and is more than enough on x86.

```
 offset  contents
 ------  ---------------------------------------------------------------
      0  identity: magic, version, flags, data_offset, data_capacity,
         max_payload, init_state
    128  write               (producer)
    256  watermark           (producer)
    384  read                (consumer)
    512  producer_waiting
    640  consumer_waiting
    768  producer_heartbeat
    896  consumer_heartbeat
   1024  mutex and condition variables, used only by versions before 1.4.0, on Linux
   1280  version 1: data region starts here
         version 2: statistics counters, data region starts at 1536
```

These offsets are for Linux and macOS. Compile-time assertions pin them. Windows
computes its own data offset.

**Creation.** The creator makes the object exclusively, with owner-only
permissions, and sizes it once. It fills in the header, then stores `init_state`
with release ordering. An opener waits up to 5 seconds for that store, then checks
the magic number, the version and the sizes before using anything. The checks are
written as subtractions so that hostile values cannot overflow them.

**Versions and flags.** Openers check the version exactly and ignore flag bits
they do not know. A feature that changes how bytes are laid out cannot rely on
being ignored, so two flags are backed by something an old library does check:

| Creation flag | What changes | What an older library reports |
|---|---|---|
| none | version 1 layout | opens normally |
| `SHUTTLE_CREATE_STATS` | version 2: two extra lines for counters | `SHUTTLE_ERR_BAD_VERSION` |
| `SHUTTLE_CREATE_ALIGNED_SPANS` | data offset rounded up to a page, page-sized frame padding | `SHUTTLE_ERR_CORRUPT` |
| other creation flags | nothing an opener must act on | opens normally |

**Page-aligned spans.** With this flag, a frame is a page holding the length,
followed by the payload rounded up to whole pages. "Page" means the system page:
4 KiB on x86-64, 16 KiB on Apple silicon. The cost is up to `2 * page - 9` bytes
per message. With 4 KiB pages, a 4 KiB message uses only half of its space, while
a 1 MiB message loses 0.4%.

## Where a segment can live

| Backing | Created with | Name |
|---|---|---|
| POSIX shared memory (default) | `shuttle_create`, `shuttle_create_ex` | `/name`, up to 254 characters on Linux and 30 on macOS |
| Reserved huge pages (Linux) | `SHUTTLE_CREATE_HUGETLB_2MB` or `_1GB` | same names; stored as a file on a hugetlbfs mount |
| Ordinary file | `shuttle_create_file` | an absolute path |

- `shuttle_open` looks in shared memory, then on each hugetlbfs mount, so openers
  need no flag. If huge pages are not available, creation fails with
  `SHUTTLE_ERR_NO_HUGEPAGES`. It never falls back to normal pages.
- `SHUTTLE_CREATE_HUGEPAGES` is different. It is a hint for ordinary shared
  memory, and the kernel may ignore it.
- Files have their own three functions because a path and a shared memory name
  cannot be told apart by looking at the string.
- A file-backed segment is not durable storage. The library never calls `msync`,
  and a file left over from a crash is not a queue you can resume.
- On file-backed channels the consumer also asks the kernel to load unread pages
  early. On the one host measured, this was not a speedup (E4 in
  [EXPERIMENTS.md](EXPERIMENTS.md)).

## The platform layer

`include/shuttle/platform.hpp` is the only file allowed to test for an operating
system. Everything that differs between systems is a function there with one body
per platform: creating and mapping segments, parking and waking, the clock, the
page size, name length limits and memory hints. The rest of the code calls those
functions and contains no `#ifdef` for a platform.

Windows support is a third branch in the same file. It uses named file mappings
and `WaitOnAddress`. CI compiles it and runs a smoke test. It has
no file-backed channels and no crash test suite, `shuttle_unlink` cannot remove a
name there (the name goes away with its last handle), and no performance is
claimed. It is a starting point, not a supported platform.

The CUDA module sits outside the core. It sends a small descriptor of a GPU buffer
as an ordinary message, so the GPU data itself never enters the channel. The
descriptor code is tested on the CPU. The code that calls CUDA has never run on
a GPU. It has only been built and exercised against stand-in headers. See
[CUDA_DESIGN.md](CUDA_DESIGN.md).

## C ABI freeze

The eleven original functions keep their signatures and behavior for good:
`shuttle_create`, `shuttle_open`, `shuttle_close`, `shuttle_unlink`,
`shuttle_write`, `shuttle_read`, `shuttle_acquire_write`, `shuttle_commit_write`,
`shuttle_acquire_read`, `shuttle_release_read` and `shuttle_keepalive`.

New features arrive only as new functions or new flag bits, so
`SHUTTLE_ABI_VERSION` is still 1 and the shared library is still
`libshuttle_c.so.1`:

| ABI step | Added |
|---|---|
| 1.1 | `shuttle_create_ex`, huge page hint |
| 1.2 | `shuttle_get_stats`, counters, reserved huge pages |
| 1.3 | `SHUTTLE_DROP_NEWEST` and its return value `SHUTTLE_DROPPED` |
| 1.4 | file-backed channels, page-aligned spans, `shuttle_peek_next` |

Steps 1.2 to 1.4 were released together as 1.4.0.

Errors are negative integers. `SHUTTLE_DROPPED` is positive and is not an error,
so test for `rc < 0` rather than `rc != SHUTTLE_OK`. No C++ exception crosses the
boundary.

A default channel pays almost nothing for the optional features. Each one is
decided once, when the producer or consumer is set up, and costs a predictable
branch when it is off. `shuttle_create` still writes the version 1 layout.

The Python and Rust packages are built on this ABI. Python invalidates its
`memoryview` on release. In Rust, keeping a payload after its release does not
compile. The C++ classes are not covered by the freeze.

## What the tests establish

The library was built in steps that each added one new difficulty: ring logic,
then threads and processes, then memory ordering, then sleeping and waking, then
crashes. The tests follow the same order. `ctest -N` lists them.

| Area | What is checked |
|---|---|
| Ring logic | 200,000 random operation pairs, with every invariant checked after each. The sequence is seeded, so the wrap counts are exact: 19,267 and 1,496 in the two configurations. The test fails below 19,000 and 1,400. |
| Two processes | At least 1 GiB moved between processes and compared byte for byte, plus runs with one side much slower than the other. |
| Wrapping | A run that wraps constantly, about 57,000 times in 200,000 messages. It fails below 25,000. |
| Large frames | Every resting offset and frame size of a small ring, to prove the empty rewind leaves nothing stuck. |
| Sleep and wake | 100,000 paced messages with no lost wakeup, no wake-up call made when the peer is awake, and an idle peer limited to 30 ms of CPU over about 3 seconds. |
| Crashes | The peer is killed with SIGKILL mid-reservation and while holding the header's mutex, and the survivor must return `PEER_DEAD`. It is also killed while parked and replaced, ten times per side, and the survivor must keep going. The robust mutex test also runs a deliberately wrong recovery, to show that the test can fail. |
| Other languages | Byte-exact transfers from C++ to Python and Rust, the same error codes in all three, and Rust code that must not compile. |
| Optional features | One or more tests per feature, including file-backed crash tests and 10,000 or more aligned-span operations. |
| Hostile input | Two libFuzzer harnesses in `fuzz/`, one for ring operations and one for header validation. The second found an integer overflow that let a forged segment pass the length check. It was fixed in 1.4.0. |

**Sanitizers.** The suite runs under AddressSanitizer with UBSan, and separately
under ThreadSanitizer. `libshuttle_c` itself is built without them because Python
and Rust programs load it and have no sanitizer runtime. To cover that code anyway,
`shuttle_cabi_threads_test` compiles `src/shuttle_c.cpp` directly into a sanitized
program and runs both ends on threads. ThreadSanitizer only sees races inside one
process.

**What CI leaves out.** Five timing tests are excluded, because shared runners
give meaningless timings: `bench_g71`, `park_latency`, `wake_under_load`,
`nocopy_cpu` and `trickle`. Run them on a quiet machine. CI runs everything else
under both sanitizers on Linux and macOS, and without sanitizers on Linux with GCC
and Clang. Separate jobs test the installed package, the Python and Rust packages,
one minute of fuzzing per harness, the CUDA code against a fake runtime and the Windows smoke
test.

**Skips.** Tests for features the host lacks pass without checking them. Reserved
huge pages need a machine with a hugetlbfs mount, and robust mutexes are
Linux-only.

## Reading the benchmark

[EXPERIMENTS.md](EXPERIMENTS.md) holds the measurements. This section covers what
the README table leaves out.

**What is timed.** From the moment the producer finishes filling the payload to
the moment the consumer has all of it. For Shuttle that means holding a pointer.
For the other two it means having read all 50 MB into its own buffer. So the table
compares handing over memory with copying it, which is the point of the library.
It does not include the time either program spends using the data.

**The baselines are not handicapped.** The HTTP side sends a raw body over a
kept-alive connection with `TCP_NODELAY`. Both sockets get 4 MB buffers.

**Where the ratios come from.** Each of the ten runs has its own ratio, and
EXPERIMENTS.md reports the median of those ten: 1,759x and 1,826x. Dividing the
median times in the README table gives 1,675x and 1,850x instead. The two methods
differ because the middle run for one column is not the middle run for another,
and because 4.0 µs is itself rounded. The README says 1,700x and 1,800x, which is
as precise as the data allows. Single runs ranged from 1,443x to 1,946x for the
Unix socket and from 1,672x to 2,115x for HTTP.

**Other hosts give other ratios:**

| Host | Shuttle | vs Unix socket | vs HTTP |
|---|---|---|---|
| Apple M3, macOS, ten runs, 2026-08-17 (README table) | 4.0 µs | 1,759x | 1,826x |
| Same machine, less background load, 2026-08-18 | 4.2 µs | 1,536x | 1,724x |
| Docker container on the same Mac | 24 µs | 482x | 541x |
| Linux x86-64 cloud VM, three runs, 2026-08-08 | 63.5 µs | 125x | 384x |

The Docker row is carried over from an earlier README. It has no entry in
EXPERIMENTS.md, so there is no run log behind it. The 2026-08-18 run was slightly
worse than the one in the README, by an amount within noise for Shuttle's own
time, and the earlier figures were kept. Bare-metal Linux, the production target,
has not been measured.

**The 16 KB streaming figures changed meaning** on 2026-08-17. Older ones include
process startup and cannot be compared with newer ones. E7 explains why.

## Source map

| File | Contents |
|---|---|
| `include/shuttle/shuttle_c.h` | the C ABI: functions, flags and error codes |
| `include/shuttle/shuttle.hpp` | C++ functions to create, open, validate and remove channels |
| `include/shuttle/spsc.hpp` | `Producer` and `Consumer`: the data path, parking and liveness |
| `include/shuttle/bipbuffer.hpp` | frame sizes and the single-threaded ring logic |
| `include/shuttle/header.hpp` | the segment header, layout versions and flag bits |
| `include/shuttle/platform.hpp` | everything specific to an operating system |
| `include/shuttle/shuttle_cuda.h`, `src/shuttle_cuda.cpp` | experimental CUDA descriptor module |
| `src/shuttle.cpp` | implementation of `shuttle.hpp` |
| `src/shuttle_c.cpp` | the C ABI on top of the C++ classes |
| `tests/` | the test suite; `tests/ffi/` checks the ABI from Python and Rust |
| `fuzz/` | libFuzzer harnesses |
| `bench/` | the three-transport benchmark |
| `tools/inspect.cpp` | `shuttle_inspect`, which prints a channel's header without changing it |
| `bindings/python/`, `bindings/rust/` | the installable packages |
| `cmake/` | templates for `find_package` and pkg-config |
