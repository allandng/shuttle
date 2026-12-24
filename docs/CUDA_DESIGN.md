# CUDA IPC interop: design notes (experimental)

> **Status: experimental and not part of the supported v1 surface.** Nothing in
> this module has run on a GPU. The host-side descriptor codec is unit-tested.
> The device code has only been compiled, in CI against a stub header, and it has
> a [known bug](#the-handle-cache). Do not build a product on this. See
> [What is proven and what is not](#what-is-proven-and-what-is-not).

## The problem

Shuttle moves bytes between same-host processes with no copy. But a producer
whose data already lives in GPU memory has no cheap way to share it: to put it
on the byte channel it must first copy device -> host, and the consumer copies
host -> device again. For a pipeline where both ends already run on the device,
those two copies are the entire cost, and they defeat the point.

CUDA already solves the sharing primitive. `cudaIpcGetMemHandle` turns a device
allocation into an opaque handle a *different process on the same host* can pass
to `cudaIpcOpenMemHandle` to map the same physical device memory into its own
address space. What CUDA does not provide is a transport for the handle. Shuttle
can be that transport.

## The idea in one line

**The GPU data never touches the channel. A small descriptor does.**

The producer packs a fixed-layout descriptor — the 64-byte `cudaIpcMemHandle_t`,
the owning device ordinal, a byte offset+length into the allocation, and an
optional `cudaIpcEventHandle_t` — and sends it as an ordinary Shuttle message.
The consumer reads that message, unpacks the descriptor, and calls
`cudaIpcOpenMemHandle` to get a device pointer it can read directly. The bytes
that cross the channel are ~160, regardless of whether the shared allocation is
16 KB or 16 GB.

```
producer                                   consumer
--------                                    --------
have base (device allocation)
cudaIpcGetMemHandle(&h, base)
pack descriptor -> 160 bytes
shuttle_write(ch, desc_bytes, 160) ───────► shuttle_read(ch, buf, ...)
                                            shuttle_cuda_desc_unpack(buf,...)
                                            cudaIpcOpenMemHandle(&base, h, ...)
                                            (optional) cudaStreamWaitEvent(evt)
                                            <read device memory at base+offset>
                                            cudaIpcCloseMemHandle(base)
```

## Why part of this is testable

The descriptor is just bytes. The two CUDA handles are opaque 64-byte blobs that
the codec copies and never interprets, so the codec is plain host code and needs
no CUDA headers. `tests/cuda_desc_test.cpp` runs it without a GPU: round trips,
the exact wire layout, rejection of malformed images, and random and truncated
buffers through `unpack`.

Everything that calls CUDA is behind a compile guard.

## The descriptor

Defined in `include/shuttle/shuttle_cuda.h`:

| offset | size | field          | notes                                        |
|-------:|-----:|----------------|----------------------------------------------|
|   0    |  4   | `magic`        | `0x53435544` ('S''C''U''D'), little-endian   |
|   4    |  4   | `version`      | `1`; checked exactly, unknown version rejected |
|   8    |  4   | `device`       | `int32`, owning CUDA device ordinal, `>= 0`  |
|  12    |  4   | `flags`        | only `HAS_EVENT` (0x1) defined; other bits must be 0 |
|  16    | 64   | `mem_handle`   | `cudaIpcMemHandle_t`, opaque                 |
|  80    |  8   | `offset`       | byte offset of payload within the allocation |
|  88    |  8   | `len`          | payload length, `> 0`                        |
|  96    | 64   | `event_handle` | `cudaIpcEventHandle_t`, all-zero unless `HAS_EVENT` |
| **160**|      | **total**      | `SHUTTLE_CUDA_DESC_WIRE_SIZE`                 |

`validate()` enforces: correct magic and version, `len > 0`, `device >= 0`, no
unknown flag bits, and event-handle consistency (`HAS_EVENT` set **iff** the
event handle is nonzero). It **cannot** check that the handle names a live
allocation — that is a device-runtime question, not a host one, and no host code
can answer it.

### Endianness decision

**The wire format is fixed little-endian, packed field by field.** It is not a
`memcpy` of the struct.

A `memcpy` with `static_assert(sizeof == 160)` would also work. CUDA IPC is
same-host by construction, so both ends always share a byte order. Explicit
packing was chosen because it does not depend on struct padding or on the host's
byte order, which lets the test pin exact bytes at exact offsets and catch a
silent layout change. Only the scalar fields are byte-ordered. The two handles
are copied as they are. `sizeof(shuttle_cuda_desc) == 160` is still asserted, as
an early warning.

## How it rides the existing channel

Nothing about the byte channel changes. The descriptor is a normal payload:

```c
/* producer */
shuttle_cuda_desc d;
shuttle_cuda_desc_init(&d);                 /* stamps magic + version */
/* ... fill device/offset/len/mem_handle, e.g. via the device-glue helper ... */
uint8_t buf[SHUTTLE_CUDA_DESC_WIRE_SIZE];
int n = shuttle_cuda_desc_pack(&d, buf, sizeof buf);   /* 160 or negative */
if (n < 0) return n;
int rc = shuttle_write(ch, buf, (size_t)n, 0);
if (rc < 0) return rc;

/* consumer */
uint8_t buf[SHUTTLE_CUDA_DESC_WIRE_SIZE];
long n = shuttle_read(ch, buf, sizeof buf, 0);
if (n < 0) return (int)n;
shuttle_cuda_desc d;
if (shuttle_cuda_desc_unpack(buf, (size_t)n, &d) == SHUTTLE_CUDA_OK) {
    /* d is guaranteed structurally valid here */
    void* p; int cuda_err;
    int rc = shuttle_cuda_open(&d, &p, &cuda_err);   /* CUDA build only */
    if (rc < 0) return rc;
    /* read device memory at p; `offset` is already added ... */
    shuttle_cuda_close(p, &cuda_err);
}
```

The descriptor is small enough that the copy path (`shuttle_write` /
`shuttle_read`) is the natural fit.

## Lifetime hazards

**Shuttle's SPSC borrow semantics govern the DESCRIPTOR bytes, not the device
memory.** When the consumer holds a borrow of the message, the zero-copy
contract guarantees *those 160 descriptor bytes* stay valid until release. It
guarantees **nothing** about the GPU allocation the descriptor points at. The
device memory is owned by the producer's CUDA context and lives entirely outside
Shuttle's knowledge.

Three races are the application's responsibility:

1. **Producer frees the allocation while the consumer is still reading it.**
   Once the descriptor is sent, Shuttle is done. If the producer calls
   `cudaFree` (or lets the allocation go out of scope) before the consumer
   finishes, the consumer's mapped pointer dangles — a use-after-free in device
   memory that no channel rule can prevent. The application must keep the
   allocation alive across the whole borrow, by a protocol Shuttle does not
   provide (e.g. an ack message on a return channel).

2. **In-flight kernels vs. the read.** Even if the allocation is alive, the
   producer's writes to it may still be queued on a CUDA stream when the
   descriptor arrives. The consumer reading "now" can read *stale or partially
   written* data. This is what the optional **event handle** is for: the
   producer records a `cudaEvent_t` (created `cudaEventInterprocess |
   cudaEventDisableTiming`) after its writes, ships the event handle in the
   descriptor, and the consumer does `cudaStreamWaitEvent` on the opened event
   before launching its own read. That makes the cross-process, cross-stream
   ordering explicit. **This event path has never run.** It is also incomplete:
   the module exports the event handle on the producer side, but has no helper to
   open it. The consumer must call `cudaIpcOpenEventHandle` itself.

3. **The borrow-vs-kernel race in practice.** Releasing the Shuttle borrow says
   "I am done with the descriptor bytes," which is *not* the same as "my GPU
   read kernel has finished." A consumer that releases the borrow and then lets
   the producer proceed, while its own read kernel is still queued, reintroduces
   race (2) from the other side. The correct discipline (event round-trip, or a
   completion ack) is application-level and, again, unproven here.

### The handle cache

A consumer may receive the same allocation in two descriptors. The device code
assumes that `cudaIpcOpenMemHandle` will not open the same handle twice in one
process, so it opens once and shares the pointer. It keeps a per-process,
reference-counted cache keyed by the 64 handle bytes (`src/shuttle_cuda.cpp`).
That assumption has not been checked. Newer CUDA releases may count references
themselves, which would make the cache unnecessary.

`shuttle_cuda_close` receives a pointer that already includes `offset`, so the
cache also records which allocation each returned pointer came from. Close each
pointer exactly as `shuttle_cuda_open` returned it, once per open.

`SHUTTLE_CUDA_ERR_ALREADY_OPEN` is defined but never returned.

## What is proven and what is not

**Proven, without a GPU:**

- The descriptor codec (`init`, `pack`, `unpack`, `validate`). Round trips are
  byte-exact, the wire layout matches expected bytes, every malformed image is
  rejected with the right error, and 200,000 random buffers plus every truncated
  length are refused without reading out of bounds. This is
  `tests/cuda_desc_test.cpp`. The Linux and macOS jobs run it under
  AddressSanitizer and ThreadSanitizer.
- The bookkeeping in the device code: `tests/cuda_glue_test.cpp` compiles it
  against a fake `cuda_runtime.h` (`tests/fake_cuda/`) and checks that closing a
  pointer releases the right allocation. The fake says nothing about how CUDA
  behaves. With a real toolkit, `-DSHUTTLE_CUDA=ON` builds the same source
  against the real headers. CI does not do that.

**Not proven (needs hardware this project has not run on):**

- That cross-process device memory actually becomes visible through the opened
  handle. **Never tested.**
- That the event handle synchronizes producer and consumer streams correctly —
  the entire ordering story in hazard (2)/(3) above. **Never tested.**
- How the handle cache behaves against the real `cudaIpcOpenMemHandle`.
- Performance. There is no benchmark. Whether this is faster than a device-host-device
  round-trip for a given size is an open question, not a result.
- Multi-GPU and MIG behavior: whether the `device` field is sufficient, whether
  peer access must be enabled, whether MIG partitions can share handles at all.
- The borrow-vs-kernel lifetime race in practice. This is the hardest part, and
  it needs a real device and a test that can fail.

## Scope

This module is not part of the frozen C ABI. It adds nothing to `shuttle_c.h` and
does not change the segment layout or `SHUTTLE_ABI_VERSION`. It is off by default
(`-DSHUTTLE_CUDA=ON` turns it on).

Before it could be supported, it would need a machine with GPUs, a two-process
byte-exact transfer test, an event-synchronization test that can fail, and a
benchmark against copying through the host. See
[ROADMAP.md](ROADMAP.md#cuda-ipc).
