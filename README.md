# Shuttle

[![CI](https://github.com/allandng/shuttle/actions/workflows/ci.yml/badge.svg)](https://github.com/allandng/shuttle/actions/workflows/ci.yml)

Shuttle is a C++17 library for passing large binary messages between two
processes on the same machine. Both processes map the same block of shared
memory. One writes a message into it and the other reads it in place, with no
copy in between ("zero-copy"). Each channel is one-way and SPSC: a single
producer and a single consumer. It was built for local AI programs that exchange
audio frames, embeddings and tensors, and it works from C, C++, Python and Rust.

## Benchmark

Handing one 50 MB message from producer to consumer:

| Transport | Median time | Compared with Shuttle |
|---|---|---|
| Shuttle | 4.0 µs | |
| Unix domain socket | 6.7 ms | about 1,700x longer |
| HTTP over localhost | 7.4 ms | about 1,800x longer |

These are development figures from an Apple M3 laptop, not bare-metal Linux,
which has not been measured yet. Ratios swing by up to about 20% between runs, so
read them as orders of magnitude. Time spent filling the payload is excluded for
all three. Method and raw runs, including slower ones from a Linux VM, are in
[docs/EXPERIMENTS.md](docs/EXPERIMENTS.md).

## When to use it

Good fit:

- Two processes on one machine exchange large messages, or many of them.
- The data is already flat bytes: PCM audio, `float32` arrays, image buffers.

Poor fit:

- The processes are on different machines, or many need to share one channel.
- Messages must survive a crash or reboot. Shuttle is not a durable queue.
- You want schemas or serialization. Shuttle only moves bytes.

## Quick start

You need Linux or macOS 14.4+, a C++17 compiler and CMake 3.25+. The tests also
need `python3` with `cffi`, and `rustc`.

```sh
cmake -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build -j

# run the tests, minus the ones that measure timing and need a quiet machine
ctest --test-dir build --output-on-failure \
  -E "bench_g71|park_latency|wake_under_load|nocopy_cpu|trickle"

# run the two-process example
./build/examples/shuttle_example_consumer &
./build/examples/shuttle_example_producer
```

The example's source is in [examples/](examples/). These are the core calls, with
both ends in one program to keep it short:

```c
#include <shuttle/shuttle_c.h>
#include <stdio.h>
#include <string.h>

int main(void) {
    int err;            /* name, ring capacity, largest message (in bytes) */
    shuttle_channel* tx = shuttle_create("/hello", 1 << 20, 1 << 16, &err);
    shuttle_channel* rx = shuttle_open("/hello", &err);
    if (tx == NULL || rx == NULL) return 1;
    void* span;
    if (shuttle_acquire_write(tx, &span, 5, 0) < 0) return 1;
    memcpy(span, "hello", 5);     /* write straight into shared memory */
    shuttle_commit_write(tx, 5);  /* make it visible to the consumer */
    const void* p;
    size_t len;
    if (shuttle_acquire_read(rx, &p, &len, 0) < 0) return 1;
    printf("%.*s\n", (int)len, (const char*)p);  /* read it in place */
    shuttle_release_read(rx);                    /* p is invalid after this */
    shuttle_close(rx);
    shuttle_close(tx);
    return shuttle_unlink("/hello");             /* remove the channel */
}
```

## Use it in your project

**C and C++.** Link `shuttle::c`, the shared library with the stable C interface.
(`shuttle::core` is a static library with the C++ classes, which carry no
compatibility promise.)

```cmake
add_subdirectory(path/to/shuttle shuttle)   # or: find_package(shuttle 1.4 REQUIRED)
target_link_libraries(my_app PRIVATE shuttle::c)
```

Install the build from above to use `find_package` or pkg-config:

```sh
cmake --install build --prefix $HOME/.local
export PKG_CONFIG_PATH=$HOME/.local/lib/pkgconfig   # lib64 on some systems
cc main.c -o my_app $(pkg-config --cflags --libs shuttle)
LD_LIBRARY_PATH=$HOME/.local/lib ./my_app   # DYLD_LIBRARY_PATH on macOS
```

**Python** (3.8+). Run `pip install ./bindings/python` and set `SHUTTLE_C_LIB` to
the full path of your built `libshuttle_c.so`. [Python guide](bindings/python/README.md).

```python
from shuttle_ipc import Channel
tx = Channel.create("/py-demo", capacity=1 << 20, max_payload=1 << 16)
rx = Channel.open("/py-demo")
tx.write(b"hello")
with rx.acquire_read() as view:   # read-only memoryview, no copy
    print(bytes(view))
Channel.unlink("/py-demo")
```

**Rust** (1.64+). Depend on `bindings/rust/shuttle` by path. Set `SHUTTLE_LIB_DIR`
to the library's directory when building and `LD_LIBRARY_PATH` to the same place
when running. [Rust guide](bindings/rust/README.md).

```rust
let mut tx = shuttle::Channel::create("/rs-demo", 1 << 20, 1 << 16)?.into_producer();
let mut rx = shuttle::Channel::open("/rs-demo")?.into_consumer();
tx.write(b"hello")?;
let msg = rx.acquire_read()?;   // borrowed in place, released on drop
println!("{} bytes", msg.as_slice().len());
shuttle::Channel::unlink("/rs-demo")?;
```

## How it works

[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) has the full design. In short:

- **Ring buffer that never splits a message.** Each payload is one contiguous
  run of bytes, so the consumer can always be given a plain pointer.
- **No locks while data is flowing.** Each side owns its own cursors and
  publishes them with atomic stores.
- **Blocked sides sleep.** A waiter spins briefly, then sleeps until woken.
- **Nothing is dropped by default.** A full ring makes the producer wait.
- **Crashes are detected.** If a peer dies, a blocked call returns
  `SHUTTLE_ERR_PEER_DEAD` after about 5 seconds instead of hanging. A live peer
  that may go quiet for that long must call `shuttle_keepalive` meanwhile.

## Optional features

All are off unless you ask. `SHUTTLE_CREATE_*` flags go to `shuttle_create_ex`.

| Feature | How to turn it on | What it is for |
|---|---|---|
| Drop when full | `SHUTTLE_DROP_NEWEST` on `shuttle_write` | Lose the new message rather than stall |
| Peek | `shuttle_peek_next` | See the next message's size while still holding one |
| Counters | `SHUTTLE_CREATE_STATS`, `shuttle_get_stats` | Messages and bytes written, read and dropped |
| Page-aligned payloads | `SHUTTLE_CREATE_ALIGNED_SPANS` | Pass pointers to GPU APIs that need page alignment |
| File-backed channel | `shuttle_create_file` | Channels larger than RAM or `/dev/shm` |
| Huge pages | `SHUTTLE_CREATE_HUGEPAGES` | A hint the kernel may ignore |
| Reserved huge pages | `SHUTTLE_CREATE_HUGETLB_2MB` or `_1GB` | Huge pages or an error, never a fallback (Linux only) |

## Platform support

| Platform | Status | Notes |
|---|---|---|
| Linux | Production target | Crash recovery by heartbeat; parking holds no lock a dead peer could keep |
| macOS 14.4+ | Supported | Crash recovery works the same way as on Linux |
| Windows | Experimental | Compiled and smoke-tested in CI; no file-backed channels |
| CUDA module | Experimental | Has never run on a GPU; see [docs/CUDA_DESIGN.md](docs/CUDA_DESIGN.md) |

## Testing

The suite covers randomized buffer checks, two-process stress runs, killing a
peer mid-transfer, and calls from Python and Rust. CI runs it on Linux and macOS
under AddressSanitizer and ThreadSanitizer. `make test` and `make tsan` do the
same on your machine. Details are in
[What the tests establish](docs/ARCHITECTURE.md#what-the-tests-establish).

## Documentation

| Document | Contents |
|---|---|
| [docs/API.md](docs/API.md) | Every C function, flag and error code |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | How the library works inside |
| [docs/EXPERIMENTS.md](docs/EXPERIMENTS.md) | Dated measurements and what they do not show |
| [docs/ROADMAP.md](docs/ROADMAP.md) | What may come next, and what will not |
| [SECURITY.md](SECURITY.md) | What Shuttle defends against, and how to report a problem |

## Repository layout

```
include/shuttle/  src/   the library: headers and implementation
examples/                a small producer and consumer in C and Python
bindings/                Python and Rust packages
tests/  fuzz/            test suite and fuzzers
bench/  tools/           benchmark and a channel inspector
```

## Contributing and license

Read [CONTRIBUTING.md](CONTRIBUTING.md) first: the C interface and the shared
memory layout are frozen. Releases are in [CHANGELOG.md](CHANGELOG.md). Shuttle is
under the [MIT License](LICENSE).
