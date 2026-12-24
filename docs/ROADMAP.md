# Shuttle roadmap

What has shipped, what may come next, and what will not. No dates and no
promises.

- [Shipped](#shipped)
- [Next](#next)
- [Exploratory](#exploratory)
- [Rejected](#rejected)

## Shipped

Listed because these are often suggested as future work. [API.md](API.md) has the
details, and [CHANGELOG.md](../CHANGELOG.md) has the history.

| Feature | Release |
|---|---|
| Lock-free single-producer, single-consumer data path | 1.0.0 |
| Frozen C ABI, with zero-copy Python and Rust access | 1.0.0 |
| `shuttle_inspect`, a read-only dump of a segment's header | 1.0.0 |
| [Transparent huge pages](API.md#shuttle_create_ex) | 1.1.0 |
| [Statistics counters in the segment](API.md#statistics) | 1.4.0 |
| [Reserved huge pages (hugetlbfs)](API.md#explicit-huge-pages-hugetlbfs) | 1.4.0 |
| [Drop-newest writes](API.md#drop-newest-policy-shuttle_drop_newest-v13) | 1.4.0 |
| [Page-aligned payload spans](API.md#page-aligned-payload-spans-shuttle_create_aligned_spans-v14) | 1.4.0 |
| [File-backed channels](API.md#file-backed-channels-v14) | 1.4.0 |
| [Peek](API.md#shuttle_peek_next) and [automatic prefetch](API.md#prefetch-on-file-backed-channels-madv_willneed-automatic) | 1.4.0 |

## Next

### Bare-metal Linux benchmark

Linux is the production target, and the headline latency claim is provisional
until it is measured there on real hardware. The existing Linux numbers come from
a shared cloud virtual machine: 63.5 µs median for a 50 MB blob, with a p99 that
did not repeat between runs (E1 in
[EXPERIMENTS.md](EXPERIMENTS.md#e1--three-transport-benchmark-on-current-head)).
Shared CI runners cannot settle it either.

### Known gaps

- **Cursors are checked only on open.** A hostile peer that changes one later can
  crash the process on the other end. See [SECURITY.md](../SECURITY.md).
- **Free space is checked, not reserved.** Creating a channel fails if it cannot
  fit, but another program can still use up the space afterwards. The next write
  to an untouched page then raises `SIGBUS`.
- **No test runs a file-backed channel larger than RAM.**
  `tests/filebacked_test.cpp` streams twice the channel's capacity through it,
  but not under a memory limit.
- **CI never reaches the success path for reserved huge pages**, because its
  runners have none reserved. `tests/hugetlb_test.cpp` checks the error path
  there and prints `SKIP` for the rest. The success path was checked by hand with
  `vm.nr_hugepages=64` and a 2 MB mount: a cross-process transfer matched byte
  for byte, and `/proc/self/smaps` showed 2048 kB pages on both sides.
- **The prefetch hint has not been tested on slow storage.** On the one host
  measured it was not faster (E4 in
  [EXPERIMENTS.md](EXPERIMENTS.md#e4--madv_willneed-prefetch-on-a-cold-page-cache)).

## Exploratory

Larger directions. Some code exists for the first two. Neither is supported.

### Windows to parity

An experimental backend sits behind the platform seam. It uses named file
mappings for the segment and `WaitOnAddress` for parking. CI builds it with MSVC
and runs a smoke test across threads and across two processes. What is missing:

- **Crash testing.** The heartbeat is the whole crash story, as on Linux and
  macOS. The tests that kill a process at a bad moment are
  POSIX-only and need a Windows version.
- **File-backed channels.** These calls return `SYS` for now. They would need
  `CreateFileW` plus a mapping on that handle.
- **A real `unlink`.** A Windows mapping disappears when its last handle closes,
  so `shuttle_unlink` can only report whether the name exists.
- **Python and Rust tests, and any performance measurement.**

### CUDA IPC

The aim is to share GPU memory between processes without copying it through the
host. The producer sends a 160-byte descriptor as an ordinary message, and the
consumer uses it to map the same device memory.

The descriptor encoding is host code and is tested. The part that calls CUDA has
run only against a fake of the CUDA runtime, never on a GPU. The open problem is
lifetime: the channel cannot tell when a GPU kernel has finished with the memory.
That needs hardware to solve and test. See [CUDA_DESIGN.md](CUDA_DESIGN.md).

## Rejected

### Overwrite-oldest backpressure

A producer that throws away the *oldest* queued message to make room is rejected
for all of v1.x. It would have to:

1. **Move the consumer's cursor.** Every cursor has exactly one writer. The
   memory-ordering argument in `include/shuttle/spsc.hpp` rests on that. It is
   why a cursor update can be a plain store, and why reading an old value of the
   peer's cursor is safe. A second writer to `read` breaks both.
2. **Invalidate a live borrow.** The consumer may be reading the oldest message
   in place, and the contract says those bytes stay valid until it releases them.
   Reclaiming them would be a use-after-free the consumer could not avoid.
3. **Parse frames it does not own.** To find the end of the oldest message, the
   producer would read frame headers while racing the consumer.

A consumer that wants only the newest message can get it without any of this by
[draining to the latest](API.md#freshness-without-dropping-drain-to-latest). The
consumer is also the side that knows what is stale.

### Durable channels

File-backed channels never call `msync`, and a file recovered after a crash is
not a queue to resume. Persistence would need its own design, with write ordering
and a recovery protocol.

### Falling back from reserved huge pages to normal ones

`SHUTTLE_CREATE_HUGETLB_2MB` and `_1GB` either deliver the pages or return
`NO_HUGEPAGES`. A caller who wants a fallback can retry without the flag.
`MADV_COLLAPSE` was also considered. It builds huge pages out of normal ones, so
it adds nothing to a mapping already on reserved pages.

### Wider scope

Shuttle stays same-host, one-way, with one producer and one consumer. Networking,
multiple producers or consumers, publish/subscribe and payload schemas are out of
scope.
