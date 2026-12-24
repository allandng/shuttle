# shuttle-ipc

Python bindings for [Shuttle](https://github.com/allandng/shuttle), a
shared-memory message channel between one producer process and one consumer
process. The consumer can read a message where it lies in shared memory, as a
`memoryview`, without copying it.

Works on Linux and macOS with Python 3.8 or newer.

## Install

The package is pure Python and needs the Shuttle C library, which it does not
include. From a clone of the repository:

```sh
cmake -B build -S .
cmake --build build --target shuttle_c
pip install ./bindings/python
export SHUTTLE_C_LIB=$PWD/build/libshuttle_c.so     # .dylib on macOS
```

## Example

```python
from shuttle_ipc import Channel

producer = Channel.create("/demo", capacity=1 << 20, max_payload=1 << 16)
consumer = Channel.open("/demo")            # normally in another process

producer.write(b"hello")
print(consumer.read())                      # b'hello'

producer.write(b"no copy")
with consumer.acquire_read() as payload:    # a memoryview into shared memory
    print(payload[0], len(payload))         # 110 7

consumer.close()
producer.close()
Channel.unlink("/demo")                     # remove the name
```

- Names start with `/` and have at most 254 characters (30 on macOS).
- `capacity` must be at least `max_payload + 8`. Allow room for several
  messages, or the producer will wait for the consumer after each one.
- `write` takes `bytes`, `bytearray`, NumPy arrays and any other contiguous
  buffer. `read` returns `bytes`.
- Use each side of a channel from one process and one thread at a time.

## Zero-copy

### Reading

`acquire_read()` borrows the next message. Leaving the `with` block, or calling
`release()`, gives its memory back to the producer. NumPy can use the borrow
directly:

```python
import numpy as np

with consumer.acquire_read() as payload:
    mean = np.frombuffer(payload, dtype=np.float32).mean()
```

**Finish with the data before the block ends.** After the release:

- `payload` itself raises `ValueError` when you touch it.
- A slice of `payload`, or an array built on it, cannot be blocked. It still
  works, but its contents change when the producer reuses the memory.

Use `bytes(payload)` if you need to keep the data. Closing the channel is safe
in either case: the memory stays mapped until nothing refers to it.

You can hold one borrow at a time. `peek_next()` returns the length of the
message after it, or `None` if it has not arrived.

### Writing

`acquire_write(n)` reserves `n` bytes for you to fill in place:

```python
with producer.acquire_write(5) as buf:      # sends all 5 bytes on exit
    buf[:] = b"hello"

span = producer.acquire_write(4096)         # or decide the length later
span.view[:3] = b"abc"
span.commit(3)
```

A reservation cannot be cancelled. If the `with` block raises, nothing is sent,
and further writes raise `InvalidArgs` until you call
`producer.commit_write(0)`, which sends an empty message.

## Waiting

`write`, `read`, `acquire_write` and `acquire_read` wait by default. Other
threads keep running meanwhile.

| Argument | If the call cannot proceed |
|---|---|
| none | wait |
| `nonblock=True` | raise `WouldBlock` |
| `timeout=0.5` | raise `WouldBlock` after 0.5 seconds |
| `drop_newest=True` (`write` only) | discard this message and return `False` |

- **Ctrl-C** does not interrupt a call that waits without a `timeout`; it takes
  effect when the call returns. If the program must react sooner, pass a
  `timeout` and loop. A `timeout` polls (every 50 µs to 1 ms) instead of
  sleeping, so it uses a little CPU.
- **A silent peer is taken for dead.** A waiting call raises `PeerDead` after
  about 5 seconds without a sign of life from the other side. A process that is
  alive but has nothing to send should call `keepalive()` every second or so.
  This works only after the handle has been used: write at least once first, or
  on the consumer side call `peek_next()`.

## Options

`Channel.create(..., flags=...)` takes these flags, combined with `|`:

| Flag | Effect |
|---|---|
| `CREATE_STATS` | count messages and bytes; read them with `get_stats()` |
| `CREATE_ALIGNED_SPANS` | start every payload on a page boundary, for GPU APIs; see `borrow.address` |
| `CREATE_HUGEPAGES` | ask for transparent huge pages |
| `CREATE_HUGETLB_2MB`, `CREATE_HUGETLB_1GB` | use reserved huge pages, or raise `NoHugePages` |

`Channel.create_file(path, ...)`, `open_file` and `unlink_file` keep the channel
in a file instead of shared memory, so it can be larger than RAM.

Some of these flags stop older versions of the library from opening the channel.
[docs/API.md](https://github.com/allandng/shuttle/blob/main/docs/API.md) has the
details, and covers everything else about the underlying C API.

## Errors

Every failure raises a subclass of `ShuttleError`, with the C error code in
`.code`. The classes are named after the
[C codes](https://github.com/allandng/shuttle/blob/main/docs/API.md#error-codes):
`SHUTTLE_ERR_NOT_FOUND` is `NotFound`, and so on. Two differ:
`SHUTTLE_ERR_MSG_TOO_LARGE` is `TooBig`, and `SHUTTLE_ERR_SYS` is `SysError`.

`LibraryNotFoundError` means the C library could not be loaded. It is looked for
in this order:

1. the `library=` argument of `Channel.create` and `Channel.open`;
2. the file named by `SHUTTLE_C_LIB`;
3. the system's library directories and `LD_LIBRARY_PATH` (`DYLD_LIBRARY_PATH`
   on macOS), so nothing needs setting after `cmake --install`.

## Tests

```sh
pip install -e "./bindings/python[test]"
pytest bindings/python/tests                # with SHUTTLE_C_LIB set as above
```
